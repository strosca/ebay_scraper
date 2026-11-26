"""Weboberfläche „eBay-Radar“: Angebote ansehen, Suchaufträge verwalten, Status. Nur Standardbibliothek."""

from __future__ import annotations

import base64
import hmac
import html
import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode, urlsplit

from .api import EbayApiError
from .config import Config, ConfigError, load_credentials
from .filters import prefilter, select_candidates
from .health import problems, run_checks
from .market import MarketStore, delta_pct
from .jsonio import read_json
from .results import Offer, latest_run, list_days, load_gems, load_inbox, load_rejected
from .search import is_auction, run_search, summary_price, summary_shipping, summary_total
from .storage import SeenStore
from .tasks import (CONDITION_LABELS, SearchSpec, TaskError, delete_task, load_tasks, set_enabled, spec_from_dict,
                    upsert_task)

log = logging.getLogger(__name__)
h = html.escape
APP_NAME = "eBay-Radar"

REASON_LABELS = {
    "defekt": "defekt", "ersatzteile": "Ersatzteile", "bastler": "Bastler", "attrappe": "Attrappe / nur Verpackung",
    "gesuch": "Gesuch", "tausch": "nur Tausch", "sas": "SAS", "ssd": "SSD / NVMe", "leergehaeuse": "Leergehäuse",
    "ohne_festplatte": "ohne Festplatte", "caddy": "Caddy / Tray", "rahmen": "Rahmen", "adapter": "Adapter",
    "kabel": "Kabel", "nas_gehaeuse": "NAS-Gehäuse", "bundle": "Bundle / Mehrfachangebot",
    "mehrere_kapazitaeten": "mehrere Kapazitäten (Fake-Verdacht)", "kapazitaet_passt_nicht": "falsche Kapazität",
    "zu_billig": "unter Mindestpreis", "verdaechtig_billig": "verdächtig billig (Median-Vergleich)",
    "unbekannte_marke": "unbekannte Marke", "eigenes_ausschlusswort": "eigenes Ausschlusswort",
    "kein_preis": "ohne Preis", "bereits_abgelehnt": "schon abgelehnt, Preis gleich",
    "bereits_in_anderer_suche": "schon in anderer Suche",
}
CATEGORY_LABELS = {"smart": "Technik", "technik": "Technik", "fake": "Fake-Verdacht", "preis": "Preis",
                   "zustand": "Zustand", "verkaeufer": "Verkäufer", "sonstiges": "Sonstiges"}
RATING_CLASS = {"good": "good", "ok": "warn", "bad": "bad", "neutral": ""}
FLASH = {"saved": "Suchauftrag gespeichert.", "deleted": "Suchauftrag gelöscht.",
         "enabled": "Suchauftrag aktiviert.", "disabled": "Suchauftrag pausiert."}
IMG_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
MAX_CHIPS = 5
ROW_PROPS = 3          # Eigenschaften in der kompakten Liste
VIEWS = ("cards", "list")
ICON_CARDS = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">'
              '<rect x="3.5" y="3.5" width="7" height="7" rx="1.5"/><rect x="13.5" y="3.5" width="7" height="7" rx="1.5"/>'
              '<rect x="3.5" y="13.5" width="7" height="7" rx="1.5"/><rect x="13.5" y="13.5" width="7" height="7" rx="1.5"/></svg>')
ICON_LIST = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true">'
             '<path d="M9 6h11M9 12h11M9 18h11"/><circle cx="4.5" cy="6" r="1" fill="currentColor"/>'
             '<circle cx="4.5" cy="12" r="1" fill="currentColor"/><circle cx="4.5" cy="18" r="1" fill="currentColor"/></svg>')


# --------------------------------------------------------------------------- Request/Response


@dataclass
class Request:
    method: str
    path: str
    query: dict[str, list[str]] = field(default_factory=dict)
    form: dict[str, list[str]] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)

    def q(self, name: str, default: str = "") -> str:
        return (self.query.get(name) or [default])[0]

    def f(self, name: str, default: str = "") -> str:
        return (self.form.get(name) or [default])[0]

    def flist(self, name: str) -> list[str]:
        return self.form.get(name) or []


@dataclass
class Response:
    status: int = 200
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)


def html_response(body: str, status: int = 200) -> Response:
    return Response(status, body.encode("utf-8"), {"Content-Type": "text/html; charset=utf-8"})


def json_response(data: Any, status: int = 200) -> Response:
    return Response(status, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                    {"Content-Type": "application/json; charset=utf-8"})


def redirect(location: str) -> Response:
    return Response(303, b"", {"Location": location})


# --------------------------------------------------------------------------- Formatierung


def eur(v: float | None, *, digits: int = 2) -> str:
    if v is None:
        return "–"
    s = f"{v:,.{digits}f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{s} €"


def num(v: Any) -> str:
    if v is None:
        return "–"
    try:
        return f"{int(v):,}".replace(",", ".")
    except (TypeError, ValueError):
        return str(v)


def de_date(iso: str | None) -> str:
    try:
        return date.fromisoformat(str(iso)).strftime("%d.%m.%Y")
    except ValueError:
        return str(iso or "")


def parse_iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def ends_text(ends_at: str | None, now: datetime | None = None) -> tuple[str, str]:
    """(Text, CSS-Klasse) für das Auktionsende."""
    end = parse_iso(ends_at)
    if not end:
        return "", ""
    now = now or datetime.now(timezone.utc)
    secs = (end - now).total_seconds()
    if secs <= 0:
        return "beendet", "muted"
    hours, minutes = int(secs // 3600), int(secs % 3600 // 60)
    local = end.astimezone()
    if hours < 1:
        return f"endet in {minutes} Min.", "bad"
    if hours < 24:
        return f"endet in {hours} Std. {minutes} Min. ({local:%H:%M})", "warn"
    return f"endet {local:%d.%m. %H:%M}", ""


def ends_short(ends_at: str | None, now: datetime | None = None) -> tuple[str, str]:
    """Kurzform für die Liste: ("4 Std.", "warn")."""
    end = parse_iso(ends_at)
    if not end:
        return "", ""
    secs = (end - (now or datetime.now(timezone.utc))).total_seconds()
    if secs <= 0:
        return "beendet", ""
    if secs < 3600:
        return f"{int(secs // 60)} Min.", "bad"
    if secs < 86400:
        return f"{int(secs // 3600)} Std.", "warn"
    return f"bis {end.astimezone():%d.%m.}", ""


def _cookie(req: "Request", name: str) -> str:
    for part in req.headers.get("cookie", "").split(";"):
        key, _, value = part.strip().partition("=")
        if key == name:
            return value
    return ""


def unit_text(unit_price: dict[str, Any] | None) -> str:
    if not unit_price:
        return ""
    unit = str(unit_price.get("unit") or "")
    value = unit_price.get("value")
    if unit.startswith("€/"):
        return f"{eur(value)}/{h(unit[2:])}"
    return f"{h(str(value))} {h(unit)}"


# --------------------------------------------------------------------------- Layout

CSS = """
:root{--bg:#f4f5f7;--card:#fff;--text:#14161a;--muted:#5b6270;--line:#e2e5ea;--accent:#1d5fd6;--accent-ink:#fff;
--chip:#eceff3;--good:#166534;--good-bg:#dcfce7;--warn:#92400e;--warn-bg:#fef3c7;--bad:#b91c1c;--bad-bg:#fee2e2;
--shadow:0 1px 2px rgba(0,0,0,.06),0 2px 8px rgba(0,0,0,.04);color-scheme:light}
@media (prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#181b21;--text:#e9ebef;--muted:#9aa1ad;--line:#2a2f38;
--accent:#6aa0ff;--accent-ink:#0b1020;--chip:#232831;--good:#86efac;--good-bg:#14301f;--warn:#fcd34d;--warn-bg:#3a2c0c;
--bad:#fca5a5;--bad-bg:#3b1515;--shadow:none;color-scheme:dark}}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%;text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--text);font:16px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
padding-bottom:env(safe-area-inset-bottom)}
a{color:var(--accent)}
header.top{position:sticky;top:0;z-index:10;background:var(--card);border-bottom:1px solid var(--line);
padding:0 max(16px,env(safe-area-inset-left)) 0 max(16px,env(safe-area-inset-right))}
.top-inner{max-width:1100px;margin:0 auto;display:flex;align-items:center;gap:6px;min-height:56px;min-width:0}
.ptitle{flex:1;min-width:0;font-weight:700;font-size:18px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.hactions{display:flex;align-items:center;gap:6px}
.iconbtn{display:inline-flex;align-items:center;justify-content:center;width:44px;height:44px;border-radius:12px;border:0;
background:transparent;color:var(--text);cursor:pointer;flex:none;text-decoration:none;-webkit-tap-highlight-color:transparent}
.iconbtn svg{width:22px;height:22px}
.iconbtn:active{background:var(--chip)}
@media (hover:hover){.iconbtn:hover{background:var(--chip)}}
.iconbtn.primary{background:var(--accent);color:var(--accent-ink)}
.iconbtn.danger{color:var(--bad)}
.menu-btn{margin-left:-8px}
.brand{font-weight:700;text-decoration:none;color:var(--text);white-space:nowrap;font-size:18px}
.brand span{color:var(--accent)}
.drawer{position:fixed;top:0;bottom:0;left:0;z-index:30;width:min(84vw,290px);background:var(--card);
border-right:1px solid var(--line);display:flex;flex-direction:column;gap:4px;overflow-y:auto;
padding:max(10px,env(safe-area-inset-top)) 12px calc(16px + env(safe-area-inset-bottom)) max(12px,env(safe-area-inset-left));
transform:translateX(-104%);transition:transform .22s ease;visibility:hidden}
body.menu-open .drawer{transform:none;visibility:visible;box-shadow:0 10px 40px rgba(0,0,0,.35)}
.scrim{position:fixed;inset:0;z-index:25;background:rgba(0,0,0,.45);opacity:0;pointer-events:none;transition:opacity .2s}
body.menu-open .scrim{opacity:1;pointer-events:auto}
body.menu-open{overflow:hidden}
.dhead{display:flex;align-items:center;justify-content:space-between;min-height:48px;padding:0 0 8px 8px;margin-bottom:6px;
border-bottom:1px solid var(--line)}
.ditem{display:flex;align-items:center;gap:14px;padding:12px;border-radius:12px;min-height:50px;text-decoration:none;
color:var(--text);font-weight:600}
.ditem svg{width:22px;height:22px;color:var(--muted);flex:none}
.ditem.on{background:var(--chip)}
.ditem.on svg{color:var(--accent)}
@media (hover:hover){.ditem:hover{background:var(--chip)}}
.ditem .n{margin-left:auto;font-size:13px;color:var(--muted);font-weight:500}
.sdot{margin-left:auto;width:10px;height:10px;border-radius:50%;background:var(--good);flex:none}
.sdot.warn{background:var(--warn)}
.sdot.bad{background:var(--bad)}
.sdot.info,.sdot.off{background:var(--muted);opacity:.6}
.dfoot{margin-top:auto;padding:12px 8px 0;border-top:1px solid var(--line);font-size:13px;color:var(--muted);line-height:1.6}
@media (min-width:1200px){
 body{padding-left:270px}
 .drawer{width:270px;transform:none;visibility:visible;transition:none}
 body.menu-open{overflow:auto}
 body.menu-open .drawer{box-shadow:none}
 .menu-btn,.dclose,.scrim{display:none}
}
.banner{display:flex;align-items:center;gap:10px;padding:12px 14px;border-radius:12px;margin-bottom:12px;text-decoration:none;
font-weight:600;font-size:14px}
.banner.bad{background:var(--bad-bg);color:var(--bad)}
.banner.warn{background:var(--warn-bg);color:var(--warn)}
.banner .more{margin-left:auto;font-weight:500;white-space:nowrap;opacity:.85}
.jrow{display:flex;align-items:center;gap:4px;padding:6px 6px 6px 0;border-top:1px solid var(--line)}
.jrow:first-child{border-top:0}
.jmain{flex:1;min-width:0;display:flex;flex-direction:column;gap:3px;padding:8px 6px 8px 14px;text-decoration:none;color:var(--text)}
.jtop{display:flex;align-items:center;gap:8px;min-width:0}
.jtop .sdot{margin-left:0;width:9px;height:9px}
.jt{font-weight:600;font-size:16px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.jm{font-size:13px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.jstat{display:flex;align-items:center;gap:8px;font-size:13px;color:var(--muted);flex-wrap:wrap}
.jstat b{color:var(--text);font-weight:600}
.spark{color:var(--muted);opacity:.85;flex:none;display:block}
.spark-now{fill:var(--accent)}
.markettile{display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:2px 16px;padding:14px}
.markettile .lbl{grid-column:1;grid-row:1}
.markettile .v{grid-column:1;grid-row:2;font-size:22px;font-weight:700}
.markettile .spark{grid-column:2;grid-row:1/3;width:140px;height:44px}
.markettile .d{grid-column:1/-1;grid-row:3;margin-top:4px}
.checks{display:flex;flex-direction:column}
.check{display:flex;gap:12px;align-items:flex-start;padding:12px 14px;border-top:1px solid var(--line)}
.check:first-child{border-top:0}
.check .sdot{margin:6px 0 0}
.check b{display:block;font-size:15px}
.check span.d{font-size:13px;color:var(--muted)}
main{max-width:1100px;margin:0 auto;padding:16px;min-width:0}
.stats{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;margin-bottom:12px}
h1{font-size:22px;margin:4px 0 12px}
h2{font-size:18px;margin:24px 0 10px}
h2.group{display:flex;align-items:baseline;gap:8px;flex-wrap:wrap;margin:22px 0 10px}
h2.group .muted{font-size:14px;font-weight:500}
.muted{color:var(--muted)}
.small{font-size:14px}
.flash{background:var(--good-bg);color:var(--good);padding:12px 14px;border-radius:12px;margin-bottom:12px;font-weight:600}
.error{background:var(--bad-bg);color:var(--bad);padding:12px 14px;border-radius:12px;margin-bottom:12px}
.notice{background:var(--warn-bg);color:var(--warn);padding:12px 14px;border-radius:12px;margin-bottom:12px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;box-shadow:var(--shadow)}
.empty{padding:28px 18px;text-align:center;color:var(--muted)}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;min-height:44px;padding:10px 16px;
border-radius:10px;border:1px solid var(--line);background:var(--card);color:var(--text);font:inherit;font-weight:600;
text-decoration:none;cursor:pointer;-webkit-tap-highlight-color:transparent}
.btn.primary{background:var(--accent);border-color:var(--accent);color:var(--accent-ink)}
.btn.danger{color:var(--bad)}
.btn.block{width:100%}
.btn:active{transform:translateY(1px)}
.seg{display:flex;gap:6px;overflow-x:auto;scrollbar-width:none;margin-bottom:10px}
.seg a{flex:1 0 auto;text-align:center;padding:10px 14px;border-radius:10px;background:var(--card);border:1px solid var(--line);
text-decoration:none;color:var(--muted);font-weight:600;min-height:44px;white-space:nowrap}
.seg a.on{background:var(--accent);border-color:var(--accent);color:var(--accent-ink)}
.seg .n{opacity:.8;font-weight:500}
.filters{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:8px;margin-bottom:10px}
.viewtoggle{display:flex;border:1px solid var(--line);border-radius:10px;overflow:hidden;background:var(--card)}
.viewtoggle a{display:flex;align-items:center;justify-content:center;width:42px;min-height:44px;color:var(--muted)}
.viewtoggle a+a{border-left:1px solid var(--line)}
.viewtoggle a.on{background:var(--chip);color:var(--text)}
.viewtoggle svg{width:19px;height:19px}
.list{background:var(--card);border:1px solid var(--line);border-radius:14px;overflow:hidden;box-shadow:var(--shadow)}
.row{display:grid;grid-template-columns:48px minmax(0,1fr) auto;grid-template-rows:auto auto;column-gap:12px;row-gap:3px;
align-items:center;padding:10px 14px 10px 10px;min-height:68px;text-decoration:none;color:var(--text);
border-top:1px solid var(--line);-webkit-tap-highlight-color:transparent}
.row:first-child{border-top:0}
.row:active{background:var(--chip)}
@media (hover:hover){.row:hover{background:color-mix(in srgb,var(--chip) 55%,transparent)}}
.rimg{grid-row:1/3;width:48px;height:48px;border-radius:9px;overflow:hidden;background:var(--chip)}
.rimg img{width:100%;height:100%;object-fit:cover;display:block}
.rt{font-size:15px;font-weight:600;line-height:1.3;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}
.rp{font-size:15.5px;font-weight:700;text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
.rm{display:flex;align-items:center;gap:10px;min-width:0;overflow:hidden;white-space:nowrap;font-size:12.5px;color:var(--muted);
-webkit-mask-image:linear-gradient(90deg,#000 88%,transparent);mask-image:linear-gradient(90deg,#000 88%,transparent)}
.rm b{font-weight:600;color:var(--text)}
.rs{font-size:12px;color:var(--muted);text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums}
.rtask{font-weight:600;color:var(--text)}
.rank{display:inline-flex;align-items:center;justify-content:center;min-width:20px;height:20px;padding:0 6px;border-radius:6px;
background:var(--accent);color:var(--accent-ink);font-weight:700;font-size:11.5px;flex:none}
.dot{display:inline-flex;align-items:center;gap:5px;flex:none}
.dot::before{content:"";width:7px;height:7px;border-radius:50%;background:var(--muted);opacity:.45;flex:none}
.dot.good::before{background:var(--good);opacity:1}
.dot.warn::before{background:var(--warn);opacity:1}
.dot.bad::before{background:var(--bad);opacity:1}
.v-kaufen{color:var(--good);font-weight:700;flex:none}
.v-beobachten{color:var(--warn);font-weight:700;flex:none}
.t-good{color:var(--good);font-weight:600;flex:none}
.t-warn{color:var(--warn);font-weight:600;flex:none}
.t-bad{color:var(--bad);font-weight:600;flex:none}
.t-muted{flex:none}
.rank.kaufen{background:var(--good-bg);color:var(--good)}
.rank.beobachten{background:var(--warn-bg);color:var(--warn)}
@media (max-width:599px){
 .rm{flex-wrap:wrap;white-space:normal;column-gap:10px;row-gap:1px;max-height:3.1em;line-height:1.5;
  -webkit-mask-image:none;mask-image:none}
 .rm .v-kaufen,.rm .v-beobachten{display:none}
 .reason{white-space:nowrap;max-width:100%}
}
.reason{overflow:hidden;text-overflow:ellipsis}
select,input[type=text],input[type=number],input[type=search],input[type=date],input:not([type]),textarea{width:100%;
min-height:44px;padding:10px 12px;font:inherit;font-size:16px;color:var(--text);background:var(--card);
border:1px solid var(--line);border-radius:10px}
textarea{min-height:88px;resize:vertical}
select:focus,input:focus,textarea:focus{outline:2px solid var(--accent);outline-offset:1px}
.chips{display:flex;gap:6px;overflow-x:auto;padding-bottom:4px;margin-bottom:12px;scrollbar-width:none;
scroll-snap-type:x proximity}
.chips a{scroll-snap-align:start;white-space:nowrap;padding:8px 12px;border-radius:999px;background:var(--chip);
color:var(--text);text-decoration:none;font-size:14px;min-height:36px;display:flex;align-items:center;gap:6px}
.chips a .n{font-size:12px;opacity:.7;font-weight:600}
.chips a.on{background:var(--accent);color:var(--accent-ink)}
.grid{display:grid;grid-template-columns:minmax(0,1fr);gap:12px}
@media (min-width:720px){.grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media (min-width:1060px){.grid.three{grid-template-columns:repeat(3,minmax(0,1fr))}}
.offer{display:grid;grid-template-columns:92px minmax(0,1fr);min-width:0;gap:12px;padding:12px;align-content:start}
.offer .thumb{width:92px;height:92px;border-radius:10px;overflow:hidden;background:var(--chip);display:block}
.offer .thumb img{width:100%;height:100%;object-fit:cover;display:block}
.offer .thumb .ph{display:flex;align-items:center;justify-content:center;height:100%;color:var(--muted);font-size:12px}
.offer .body{min-width:0}
.offer h3{font-size:15px;line-height:1.3;margin:2px 0 4px;font-weight:600;display:-webkit-box;-webkit-line-clamp:3;
-webkit-box-orient:vertical;overflow:hidden;overflow-wrap:anywhere}
.offer h3 a{color:var(--text);text-decoration:none}
.offer .headline{font-size:13px;color:var(--muted);margin:0 0 4px}
.price{display:flex;align-items:baseline;gap:8px;flex-wrap:wrap}
.price strong{font-size:20px}
.badges{display:flex;flex-wrap:wrap;gap:4px;margin:6px 0 0}
.b{font-size:12px;padding:3px 8px;border-radius:999px;background:var(--chip);color:var(--text);font-weight:600;
max-width:100%;overflow-wrap:anywhere;line-height:1.35}
.b .k{font-weight:500;opacity:.75;margin-right:3px}
.b.good{background:var(--good-bg);color:var(--good)}
.b.warn{background:var(--warn-bg);color:var(--warn)}
.b.bad{background:var(--bad-bg);color:var(--bad)}
.b.acc{background:var(--accent);color:var(--accent-ink)}
.b.line{background:transparent;border:1px solid var(--line);color:var(--muted);font-weight:500}
.offer .wide{grid-column:1/-1}
details.more{border-top:1px solid var(--line);padding-top:8px}
details.more summary{cursor:pointer;min-height:36px;display:flex;align-items:center;color:var(--muted);font-weight:600;font-size:14px}
details.more p{margin:6px 0}
dl.kv{display:grid;grid-template-columns:auto minmax(0,1fr);gap:2px 12px;margin:6px 0;font-size:14px}
dl.kv dt{color:var(--muted)}
dl.kv dd{margin:0;overflow-wrap:anywhere}
dl.kv dd.good{color:var(--good)} dl.kv dd.warn{color:var(--warn)} dl.kv dd.bad{color:var(--bad)}
.task{padding:14px;display:flex;flex-direction:column;gap:8px}
.task.off{opacity:.65}
.task-head{display:flex;align-items:flex-start;gap:10px}
.task-head h3{margin:0;font-size:17px;flex:1;overflow-wrap:anywhere}
.actions{display:flex;gap:8px;flex-wrap:wrap}
.actions>*{flex:1 1 auto}
.actions form{display:flex;flex:1 1 auto}
.actions form .btn{flex:1}
.switch{border:0;background:var(--chip);color:var(--muted);border-radius:999px;padding:8px 14px;min-height:40px;
font:inherit;font-size:14px;font-weight:700;cursor:pointer;white-space:nowrap}
.switch.on{background:var(--good-bg);color:var(--good)}
form.stack{display:flex;flex-direction:column;gap:14px}
fieldset{border:1px solid var(--line);border-radius:14px;padding:14px;margin:0;background:var(--card);display:flex;
flex-direction:column;gap:12px;min-width:0}
legend{font-weight:700;padding:0 6px}
label.f{display:flex;flex-direction:column;gap:6px;font-weight:600;font-size:15px}
.hint{font-weight:400;font-size:13px;color:var(--muted)}
.row2{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:10px}
.pills{display:flex;flex-wrap:wrap;gap:8px}
.pill{display:flex;align-items:center;gap:8px;padding:10px 14px;border:1px solid var(--line);border-radius:999px;
min-height:44px;cursor:pointer;font-weight:600;font-size:15px;background:var(--card)}
.pill input{width:20px;height:20px;margin:0;accent-color:var(--accent)}
.pill:has(input:checked){border-color:var(--accent);background:color-mix(in srgb,var(--accent) 12%,var(--card))}
.ferr{color:var(--bad);font-size:13px;font-weight:600}
details.adv>summary{cursor:pointer;font-weight:700;min-height:44px;display:flex;align-items:center}
.sticky-actions{position:sticky;bottom:0;background:linear-gradient(transparent,var(--bg) 30%);padding:16px 0 calc(8px + env(safe-area-inset-bottom));
display:flex;gap:10px}
.sticky-actions .btn{flex:1}
.catpick{display:flex;flex-direction:column;gap:8px}
.cat-chosen{display:flex;flex-wrap:wrap;gap:6px}
.cat-chosen:empty::before{content:"Alle Kategorien";color:var(--muted);font-size:14px}
.chip-sel{display:inline-flex;align-items:center;gap:4px;padding:4px 4px 4px 12px;border-radius:999px;
background:color-mix(in srgb,var(--accent) 14%,var(--card));border:1px solid var(--accent);font-size:14px;font-weight:600}
.chip-sel button{border:0;background:transparent;color:var(--text);font-size:18px;line-height:1;min-width:32px;min-height:32px;
cursor:pointer;border-radius:999px}
.searchrow{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:8px}
.catres{display:flex;flex-direction:column;gap:6px}
.catopt{display:flex;flex-direction:column;align-items:flex-start;text-align:left;gap:2px;padding:10px 12px;min-height:44px;
border:1px solid var(--line);border-radius:10px;background:var(--card);color:var(--text);font:inherit;cursor:pointer}
.catopt:hover,.catopt:focus{border-color:var(--accent)}
.meter{height:8px;border-radius:99px;background:var(--chip);overflow:hidden;margin:6px 0}
.meter>i{display:block;height:100%;background:var(--accent)}
pre.log{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px;font-size:12px;overflow-x:auto;
max-height:60vh;white-space:pre}
.stat{padding:14px}
.stat .v{font-size:22px;font-weight:700}
footer{max-width:1100px;margin:0 auto;padding:8px 16px 32px;color:var(--muted);font-size:13px}
"""

FAVICON = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'><rect width='64' height='64' rx='14' fill='#1d5fd6'/>"
           "<circle cx='28' cy='28' r='14' fill='none' stroke='#fff' stroke-width='5'/>"
           "<path d='M38 38l12 12' stroke='#fff' stroke-width='6' stroke-linecap='round'/>"
           "<circle cx='28' cy='28' r='4' fill='#fff'/></svg>")

JS = """
(function(){
 var b=document.body, btn=document.querySelector('[data-menu]');
 function setOpen(o){
  b.classList.toggle('menu-open',o); if(btn) btn.setAttribute('aria-expanded',o?'true':'false');
  if(o){var f=document.querySelector('#drawer .ditem.on')||document.querySelector('#drawer a'); if(f) f.focus();}
  else if(btn && document.activeElement && document.activeElement.closest('#drawer')) btn.focus();
 }
 if(btn) btn.addEventListener('click',function(){setOpen(!b.classList.contains('menu-open'))});
 document.querySelectorAll('[data-menu-close]').forEach(function(x){x.addEventListener('click',function(){setOpen(false)})});
 document.addEventListener('keydown',function(e){if(e.key==='Escape') setOpen(false)});
})();
document.querySelectorAll('select[data-autosubmit]').forEach(function(s){s.addEventListener('change',function(){s.form.submit()})});
(function(){var a=document.querySelector('.chips a.on'); if(a&&a.parentNode.scrollTo){a.parentNode.scrollTo({left:a.offsetLeft-a.parentNode.offsetLeft-16});}})();
(function(){
 var box=document.querySelector('[data-catpick]'); if(!box) return;
 var q=box.querySelector('.cat-q'), go=box.querySelector('.cat-go'), res=box.querySelector('.catres'), chosen=box.querySelector('.cat-chosen');
 function el(tag,cls,text){var e=document.createElement(tag); if(cls) e.className=cls; if(text!=null) e.textContent=text; return e;}
 function hidden(name,val){var i=document.createElement('input'); i.type='hidden'; i.name=name; i.value=val; return i;}
 function add(id,name){
  if(Array.prototype.some.call(chosen.querySelectorAll('input[name=category_ids]'),function(i){return i.value===id})) return;
  var s=el('span','chip-sel',name+' '); var b=el('button',null,'\\u00d7'); b.type='button'; b.setAttribute('aria-label','Kategorie entfernen');
  s.appendChild(b); s.appendChild(hidden('category_ids',id)); s.appendChild(hidden('category_names',name));
  chosen.appendChild(s); res.innerHTML=''; q.value='';
 }
 chosen.addEventListener('click',function(e){ if(e.target.tagName==='BUTTON') e.target.parentNode.remove(); });
 function msg(cls,text){res.innerHTML=''; res.appendChild(el('div',cls,text));}
 function search(){
  var first=(document.querySelector('[name=queries]').value.split('\\n')[0]||'').trim();
  var term=q.value.trim()||first; if(!term){msg('muted small','Suchbegriff eingeben.'); return;}
  if(!q.value.trim()) q.value=term;
  msg('muted small','Suche Kategorien …');
  fetch('/api/categories?q='+encodeURIComponent(term),{credentials:'same-origin'}).then(function(r){return r.json()}).then(function(d){
   if(d.error){msg('notice small',d.error); return;}
   if(!d.items.length){msg('muted small','Keine passende Kategorie gefunden.'); return;}
   res.innerHTML='';
   d.items.slice(0,8).forEach(function(c){
    var b=el('button','catopt'); b.type='button';
    b.appendChild(el('b',null,c.name)); b.appendChild(el('span','muted small',(c.path?c.path+' · ':'')+'ID '+c.id));
    b.addEventListener('click',function(){add(c.id,c.name)}); res.appendChild(b);
   });
  }).catch(function(){msg('error small','Kategorien konnten nicht geladen werden.')});
 }
 go.addEventListener('click',search);
 q.addEventListener('keydown',function(e){ if(e.key==='Enter'){ e.preventDefault(); search(); } });
})();
"""


def _svg(path: str) -> str:
    return (f'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" '
            f'stroke-linejoin="round" aria-hidden="true">{path}</svg>')


ICON_MENU = _svg('<path d="M4 7h16M4 12h16M4 17h16"/>')
ICON_CLOSE = _svg('<path d="M6 6l12 12M18 6L6 18"/>')
ICON_TAG = _svg('<path d="M20.6 13.4l-7.2 7.2a2 2 0 0 1-2.8 0L3 13V3h10l7.6 7.6a2 2 0 0 1 0 2.8z"/><circle cx="7.5" cy="7.5" r="1.5"/>')
ICON_SEARCH = _svg('<circle cx="11" cy="11" r="7"/><path d="M20 20l-3.5-3.5"/>')
ICON_PULSE = _svg('<path d="M3 12h4l3-8 4 16 3-8h4"/>')
ICON_PLUS = _svg('<path d="M12 5v14M5 12h14"/>')
ICON_EDIT = _svg('<path d="M4 20h4L19 9a2.8 2.8 0 0 0-4-4L4 16v4z"/><path d="M13.5 6.5l4 4"/>')
ICON_TRASH = _svg('<path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3"/>')
ICON_EYE = _svg('<path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>')


@dataclass
class NavInfo:
    offers: str = ""
    tasks: str = ""
    status_level: str = "ok"
    foot: str = ""


def layout(title: str, body: str, *, active: str = "", flash: str = "", demo: bool = False, actions: str = "",
           nav: NavInfo | None = None, banner: str = "") -> str:
    nav = nav or NavInfo()
    items = (("offers", "/", ICON_TAG, "Angebote", f'<span class="n">{h(nav.offers)}</span>' if nav.offers else ""),
             ("tasks", "/tasks", ICON_SEARCH, "Suchen", f'<span class="n">{h(nav.tasks)}</span>' if nav.tasks else ""),
             ("status", "/status", ICON_PULSE, "Status",
              f'<span class="sdot {h(nav.status_level)}" title="Zustand"></span>'))
    links = "".join(
        f'<a class="ditem{" on" if key == active else ""}" href="{href}"{" aria-current=page" if key == active else ""}>'
        f'{icon}<span>{label}</span>{extra}</a>' for key, href, icon, label, extra in items)
    flash_html = f'<div class="flash" role="status">{h(flash)}</div>' if flash else ""
    demo_html = ('<div class="notice"><b>Demo-Modus:</b> gemockte Daten, keine echten eBay-Aufrufe.</div>'
                 if demo else "")
    foot = f'<div class="dfoot">{nav.foot}</div>' if nav.foot else ""
    return f"""<!doctype html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#1d5fd6">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="referrer" content="no-referrer">
<title>{h(title)} · {APP_NAME}</title>
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<link rel="manifest" href="/manifest.webmanifest">
<style>{CSS}</style>
<noscript><style>.drawer{{position:static;transform:none;width:auto;box-shadow:none}}.menu-btn,.dclose{{display:none}}</style></noscript></head>
<body>
<header class="top"><div class="top-inner">
 <button class="iconbtn menu-btn" type="button" aria-label="Menü öffnen" aria-controls="drawer" aria-expanded="false" data-menu>{ICON_MENU}</button>
 <span class="ptitle">{h(title)}</span>
 <div class="hactions">{actions}</div>
</div></header>
<div class="scrim" data-menu-close></div>
<nav id="drawer" class="drawer" aria-label="Hauptmenü">
 <div class="dhead"><a class="brand" href="/">eBay-<span>Radar</span></a>
  <button class="iconbtn dclose" type="button" aria-label="Menü schließen" data-menu-close>{ICON_CLOSE}</button></div>
 {links}
 {foot}
</nav>
<main>{banner}{demo_html}{flash_html}{body}</main>
<footer>{APP_NAME} · Daten über die offizielle eBay Browse API</footer>
<script>{JS}</script></body></html>"""


def sparkline(values: list[float], *, label: str, width: int = 88, height: int = 26) -> str:
    """Mini-Verlauf: Linie in Zurückhaltefarbe, aktueller Wert als Punkt in Akzentfarbe, Beschreibung per <title>."""
    vals = [float(v) for v in values if v is not None]
    if len(vals) < 2:
        return ""
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1.0
    pad = 4
    step = (width - 2 * pad) / (len(vals) - 1)
    pts = [(pad + i * step, pad + (height - 2 * pad) * (1 - (v - lo) / span)) for i, v in enumerate(vals)]
    path = " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)
    x, y = pts[-1]
    return (f'<svg class="spark" viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" '
            f'aria-label="{h(label)}"><title>{h(label)}</title>'
            f'<polyline points="{path}" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round" '
            f'stroke-linecap="round"/><circle cx="{x:.1f}" cy="{y:.1f}" r="3.5" class="spark-now"/></svg>')


def delta_html(pct: float | None, *, suffix: str = " ggü. Median", compact: bool = False) -> str:
    """Abweichung vom Median: grün = deutlich günstiger, sonst neutral (günstiger ist für Käufer gut)."""
    if pct is None:
        return ""
    sign = "−" if pct < 0 else "+"
    text = f"{sign}{abs(pct):.0f} %"
    cls = "good" if pct <= -10 else ("" if pct < 5 else "line")
    if compact:
        return f'<span class="t-{cls or "muted"}" title="{h(text + suffix)}">{h(text)}</span>'
    return f'<span class="b {cls}">{h(text + suffix)}</span>'


# --------------------------------------------------------------------------- App


class WebApp:
    def __init__(
        self,
        config: Config,
        *,
        demo: bool = False,
        client_factory: Callable[[], Any] | None = None,
        password: str | None = None,
        user: str = "admin",
    ):
        self.config = config
        self.demo = demo
        self.client_factory = client_factory
        self.password = password
        self.user = user
        self._cat_cache: dict[str, list[dict[str, str]]] = {}
        self._cat_lock = threading.Lock()

    # ----------------------------------------------------------------- Routing

    def handle(self, req: Request) -> Response:
        if self.password and not self._authorized(req):
            return Response(401, "Anmeldung erforderlich".encode(),
                            {"WWW-Authenticate": f'Basic realm="{APP_NAME}", charset="UTF-8"',
                             "Content-Type": "text/plain; charset=utf-8"})
        if req.method == "POST" and not self._same_origin(req):
            return Response(403, b"Cross-Origin-Anfrage abgelehnt", {"Content-Type": "text/plain"})
        try:
            return self._route(req)
        except Exception:  # noqa: BLE001
            log.exception("Fehler bei %s %s", req.method, req.path)
            return html_response(layout("Fehler", '<div class="error">Interner Fehler – Details im Log.</div>',
                                        demo=self.demo), 500)

    def _route(self, req: Request) -> Response:
        p, m = req.path.rstrip("/") or "/", req.method
        if m == "GET" and p == "/":
            return self.page_offers(req)
        if m == "GET" and p == "/tasks":
            return self.page_tasks(req)
        if m == "GET" and p == "/tasks/new":
            return self.page_task_form(req, None)
        if m == "GET" and p == "/status":
            return self.page_status(req)
        if m == "GET" and p == "/api/categories":
            return self.api_categories(req)
        if m == "GET" and p == "/healthz":
            return Response(200, b"ok", {"Content-Type": "text/plain"})
        if m == "GET" and p == "/favicon.svg":
            return Response(200, FAVICON.encode(), {"Content-Type": "image/svg+xml", "Cache-Control": "max-age=604800"})
        if m == "GET" and p == "/manifest.webmanifest":
            return self._manifest()
        if m == "GET" and p.startswith("/img/"):
            return self.serve_image(p)
        if m == "POST" and p == "/tasks/save":
            return self.save_task(req)
        mt = re.fullmatch(r"/tasks/([a-z0-9_-]{1,40})/(edit|preview|toggle|delete)", p)
        if mt:
            tid, action = mt.groups()
            if m == "GET" and action == "edit":
                return self.page_task_form(req, tid)
            if m == "GET" and action == "preview":
                return self.page_preview(req, tid)
            if m == "POST" and action == "toggle":
                spec = self._task(tid)
                if spec:
                    set_enabled(self.config, tid, not spec.enabled)
                return redirect(f"/tasks?msg={'disabled' if spec and spec.enabled else 'enabled'}")
            if m == "POST" and action == "delete":
                delete_task(self.config, tid)
                return redirect("/tasks?msg=deleted")
        return self._page("Nicht gefunden",
                          '<div class="card empty">Seite nicht gefunden. <a href="/">Zur Übersicht</a></div>', status=404)

    def _authorized(self, req: Request) -> bool:
        auth = req.headers.get("authorization", "")
        if not auth.lower().startswith("basic "):
            return False
        try:
            user, _, pw = base64.b64decode(auth[6:]).decode("utf-8").partition(":")
        except (ValueError, UnicodeDecodeError):
            return False
        return hmac.compare_digest(user, self.user) and hmac.compare_digest(pw, self.password or "")

    @staticmethod
    def _same_origin(req: Request) -> bool:
        host = req.headers.get("host", "")
        src = req.headers.get("origin") or req.headers.get("referer") or ""
        if not src or not host:
            return True
        return urlsplit(src).netloc == host

    def _task(self, tid: str) -> SearchSpec | None:
        return next((t for t in load_tasks(self.config) if t.id == tid), None)

    def _checks(self) -> list[Any]:
        return run_checks(self.config, demo=self.demo)

    def _nav(self, checks: list[Any]) -> NavInfo:
        cfg = self.config
        tasks = load_tasks(cfg)
        active = sum(1 for t in tasks if t.is_active())
        gems_days = [d for d in list_days(cfg) if (cfg.gems_dir / f"{d}.json").exists()]
        offers = ""
        if gems_days:
            data = read_json(cfg.gems_dir / f"{gems_days[0]}.json", default={}) or {}
            offers = str(len(data.get("items", []))) if isinstance(data, dict) else ""
        levels = [c.level for c in checks]
        level = "bad" if "bad" in levels else "warn" if "warn" in levels else "ok"
        run = latest_run(cfg) or {}
        usage = read_json(cfg.cache_dir / "api_usage.json", default={}) or {}
        foot = []
        fin = parse_iso(run.get("finished_at"))
        if fin:
            foot.append(f"Letzter Abruf: {_when(fin)}")
        ana = read_json(cfg.cache_dir / "last_analysis.json", default={}) or {}
        afin = parse_iso(ana.get("finished_at"))
        if afin and ana.get("status") in ("ok", "error"):
            foot.append(f"KI-Analyse: {_when(afin)}{' ⚠' if ana.get('status') == 'error' else ''}")
        if usage.get("date") == date.today().isoformat():
            foot.append(f"API heute: {num(usage.get('api_calls', 0))} / {num(cfg.api.daily_call_limit)}")
        return NavInfo(offers=offers, tasks=f"{active} aktiv", status_level=level, foot="<br>".join(h(f) for f in foot))

    def _page(self, title: str, body: str, *, active: str = "", actions: str = "", flash: str = "",
              status: int = 200, banner: bool = True) -> Response:
        checks = self._checks()
        banner_html = ""
        if banner:
            probs = problems(checks)
            if probs:
                first = probs[0]
                more = f" (+{len(probs) - 1})" if len(probs) > 1 else ""
                banner_html = (f'<a class="banner {first.level}" href="/status" role="status">⚠ {h(first.title)}{more}'
                               f'<span class="more">Details ›</span></a>')
        return html_response(layout(title, body, active=active, flash=flash, demo=self.demo, actions=actions,
                                    nav=self._nav(checks), banner=banner_html), status)

    def _manifest(self) -> Response:
        data = {"name": APP_NAME, "short_name": APP_NAME, "start_url": "/", "display": "standalone",
                "background_color": "#f4f5f7", "theme_color": "#1d5fd6",
                "icons": [{"src": "/favicon.svg", "sizes": "any", "type": "image/svg+xml"}]}
        return Response(200, json.dumps(data).encode(), {"Content-Type": "application/manifest+json"})

    # ----------------------------------------------------------------- Bilder

    def serve_image(self, path: str) -> Response:
        parts = path.split("/")[2:]  # area, day, lid, file
        bases = {"inbox": self.config.inbox_dir, "gems": self.config.gems_dir, "rejected": self.config.rejected_dir}
        if len(parts) != 4 or parts[0] not in bases or not all(SAFE_SEGMENT.match(x) for x in parts[1:]):
            return Response(404, b"", {})
        ext = os.path.splitext(parts[3])[1].lower()
        if ext not in IMG_TYPES:
            return Response(404, b"", {})
        base = bases[parts[0]].resolve()
        file = (base / parts[1] / parts[2] / parts[3]).resolve()
        if base not in file.parents or not file.is_file():
            return Response(404, b"", {})
        return Response(200, file.read_bytes(), {"Content-Type": IMG_TYPES[ext], "Cache-Control": "max-age=86400"})

    # ----------------------------------------------------------------- Kategorien

    def api_categories(self, req: Request) -> Response:
        q = req.q("q").strip()[:80]
        if len(q) < 2:
            return json_response({"items": []})
        key = q.lower()
        with self._cat_lock:
            cached = self._cat_cache.get(key)
        if cached is not None:
            return json_response({"items": cached})
        try:
            client = self._client()
            items = client.category_suggestions(q)
        except ConfigError:
            return json_response({"error": "API-Schlüssel fehlen noch – Kategorie-ID unter „Erweitert“ eintragen."})
        except EbayApiError as exc:
            return json_response({"error": f"eBay-Fehler: {exc}"})
        with self._cat_lock:
            if len(self._cat_cache) > 500:
                self._cat_cache.clear()
            self._cat_cache[key] = items
        return json_response({"items": items})

    # ----------------------------------------------------------------- Angebote

    def page_offers(self, req: Request) -> Response:
        days = list_days(self.config)
        tasks = {t.id: t for t in load_tasks(self.config)}
        if not days:
            body = ("<div class='card empty'><p><b>Noch keine Daten.</b></p>"
                    "<p>Der Abruf läuft täglich um 18:00, direkt danach bewertet die KI die Angebote.</p>"
                    "<p><a class='btn primary' href='/tasks'>Suchaufträge ansehen</a></p></div>")
            return self._page("Angebote", body, active="offers")

        # Jeder Tab hat eigene Tage; ohne Auswahl zeigt jeder Tab seinen neuesten.
        cfg = self.config
        tab_days = {
            "gems": [d for d in days if (cfg.gems_dir / f"{d}.json").exists()],
            "inbox": [d for d in days if (cfg.inbox_dir / d / "index.json").exists()],
            "rejected": [d for d in days if (cfg.rejected_dir / f"{d}.json").exists()],
        }
        tab = req.q("tab")
        if tab not in tab_days:
            tab = next((t for t in ("gems", "inbox", "rejected") if tab_days[t]), "gems")
        wanted = req.q("day")
        seen = SeenStore(cfg.state_dir / "seen.json")
        loaders = {"gems": lambda d: load_gems(cfg, d, seen), "inbox": lambda d: load_inbox(cfg, d),
                   "rejected": lambda d: load_rejected(cfg, d, seen)}
        data: dict[str, list[Offer]] = {}
        for key, kd in tab_days.items():
            d = wanted if wanted in kd else (kd[0] if kd else "")
            data[key] = loaders[key](d) if d else []
        day = wanted if wanted in tab_days[tab] else (tab_days[tab][0] if tab_days[tab] else days[0])
        days = tab_days[tab] or [day]
        task = req.q("task")
        sort = req.q("sort", "auto")
        view_param = req.q("view")
        view = view_param if view_param in VIEWS else _cookie(req, "view")
        view = view if view in VIEWS else "cards"

        # Marktvergleich: Abweichung vom Median des jeweiligen Auftrags am jeweiligen Tag
        market = MarketStore(cfg.state_dir / "market.json")
        for group in data.values():
            for o in group:
                entry = market.on(o.search_id or "", o.day)
                if entry:
                    o.market_median = entry.get("median_eur")
                    o.market_delta = delta_pct(o.total_eur, o.market_median)

        offers = data[tab]
        order = list(tasks)
        counts: dict[str, int] = {}
        for o in offers:
            if o.search_id:
                counts[o.search_id] = counts.get(o.search_id, 0) + 1
        task_ids = sorted(counts, key=lambda i: order.index(i) if i in order else 999)
        if task and task not in task_ids:
            task = ""
        if task:
            offers = [o for o in offers if o.search_id == task]

        def link(**kw: str) -> str:
            params = {"day": day, "tab": tab, "task": task, "sort": sort,
                      "view": "list" if view == "list" else "", **kw}
            return "/?" + urlencode({k: v for k, v in params.items() if v and v != "auto"})

        tab_labels = (("gems", "Empfehlungen"), ("inbox", "Neu"), ("rejected", "Aussortiert"))
        seg = "".join(
            f'<a href="{h(link(tab=key, task="", day=""))}" class="{"on" if key == tab else ""}">{label} '
            f'<span class="n">{len(data[key])}</span></a>' for key, label in tab_labels
        )
        day_opts = "".join(f'<option value="{d}"{" selected" if d == day else ""}>{_day_label(d)}</option>' for d in days)
        sort_opts = "".join(
            f'<option value="{k}"{" selected" if k == sort else ""}>{v}</option>'
            for k, v in (("auto", "Rangliste" if tab == "gems" else "Empfohlen"), ("price", "Gesamtpreis"),
                         ("unit", "Preis je Einheit"), ("ends", "Endet bald"))
        )
        toggle = ('<div class="viewtoggle" role="group" aria-label="Darstellung">'
                  f'<a href="{h(link(view="cards"))}" class="{"on" if view == "cards" else ""}" title="Karten" '
                  f'aria-label="Karten" aria-pressed="{str(view == "cards").lower()}">{ICON_CARDS}</a>'
                  f'<a href="{h(link(view="list"))}" class="{"on" if view == "list" else ""}" title="Kompakte Liste" '
                  f'aria-label="Kompakte Liste" aria-pressed="{str(view == "list").lower()}">{ICON_LIST}</a></div>')
        filters = (f'<form class="filters" method="get" action="/"><input type="hidden" name="tab" value="{h(tab)}">'
                   f'<input type="hidden" name="task" value="{h(task)}">'
                   f'<input type="hidden" name="view" value="{h(view)}">'
                   f'<select name="day" aria-label="Datum" data-autosubmit>{day_opts}</select>'
                   f'<select name="sort" aria-label="Sortierung" data-autosubmit>{sort_opts}</select>'
                   f'<noscript><button class="btn">Anzeigen</button></noscript></form>')
        chips = ""
        if len(task_ids) > 1:
            chips = ('<nav class="chips" aria-label="Suchauftrag">'
                     f'<a href="{h(link(task=""))}" class="{"" if task else "on"}">Alle <span class="n">{len(data[tab])}</span></a>'
                     + "".join(f'<a href="{h(link(task=tid))}" class="{"on" if tid == task else ""}">'
                               f'{h(tasks[tid].label if tid in tasks else tid)} <span class="n">{counts[tid]}</span></a>'
                               for tid in task_ids) + "</nav>")

        def render(group: list[Offer], show_task: bool) -> str:
            if view == "list":
                return '<div class="list">' + "".join(_offer_row(o, tasks, show_task=show_task) for o in group) + "</div>"
            return '<div class="grid three">' + "".join(_offer_card(o, tasks, show_task=show_task) for o in group) + "</div>"

        if not offers:
            cards = f'<div class="card empty">{_empty_text(tab, data)}</div>'
        elif task or len(task_ids) <= 1:
            cards = render(_sort_offers(offers, sort), show_task=not task and len(task_ids) > 1)
        else:
            # "Alle": je Suchauftrag eine eigene Rangliste
            parts = []
            for tid in task_ids:
                group = _sort_offers([o for o in offers if o.search_id == tid], sort)
                label = tasks[tid].label if tid in tasks else tid
                more = (f' <a class="small" href="{h(link(task=tid))}">nur diese</a>')
                note = f"Top {len(group)}" if tab == "gems" else f"{len(group)} Angebot{'' if len(group) == 1 else 'e'}"
                med = group[0].market_median if group else None
                if med:
                    note += f" · Median {eur(med, digits=0)}"
                parts.append(f'<h2 class="group">{h(label)} <span class="muted">{note}</span>{more}</h2>'
                             + render(group, show_task=False))
            cards = "".join(parts)
        body = f"<nav class='seg' aria-label='Ansicht'>{seg}</nav>{filters}{chips}{cards}"
        resp = self._page("Angebote", body, active="offers", actions=toggle)
        if view_param in VIEWS:
            resp.headers["Set-Cookie"] = f"view={view_param}; Path=/; Max-Age=31536000; SameSite=Lax"
        return resp

    # ----------------------------------------------------------------- Aufträge

    def page_tasks(self, req: Request) -> Response:
        tasks = load_tasks(self.config)
        market = MarketStore(self.config.state_dir / "market.json")
        add = (f'<a class="iconbtn primary" href="/tasks/new" aria-label="Neuer Suchauftrag" '
               f'title="Neuer Suchauftrag">{ICON_PLUS}</a>')
        if tasks:
            body = '<div class="list">' + "".join(_task_row(t, self.config, market) for t in tasks) + "</div>"
        else:
            body = ('<div class="card empty"><p><b>Noch keine Suchaufträge.</b></p>'
                    '<p>Tippe oben rechts auf <b>+</b>, um den ersten anzulegen.</p></div>')
        return self._page("Suchen", body, active="tasks", actions=add, flash=FLASH.get(req.q("msg"), ""))

    def page_task_form(self, req: Request, tid: str | None, *, values: dict[str, Any] | None = None,
                       errors: dict[str, str] | None = None) -> Response:
        if values is None:
            if tid:
                spec = self._task(tid)
                if not spec:
                    return redirect("/tasks")
                values = spec.to_dict()
            else:
                values = SearchSpec(id="", label="", queries=[], detail_candidates=10).to_dict()
        body = ""
        actions = ""
        if tid:
            body = _market_tile(MarketStore(self.config.state_dir / "market.json"), tid)
            actions = (f'<a class="iconbtn" href="/tasks/{h(tid)}/preview" aria-label="Vorschau (Live-Suche)" '
                       f'title="Vorschau (Live-Suche)">{ICON_EYE}</a>')
        body += _task_form(values, errors or {}, original_id=tid, config=self.config)
        title = "Suchauftrag bearbeiten" if tid else "Neuer Suchauftrag"
        return self._page(title, body, active="tasks", actions=actions, status=400 if errors else 200)

    def save_task(self, req: Request) -> Response:
        original = req.f("original_id") or None
        ids = [i.strip() for i in req.flist("category_ids") if i.strip()]
        names = req.flist("category_names")
        names = (names + [""] * len(ids))[: len(ids)]
        for extra in re.split(r"[\s,;]+", req.f("category_custom")):
            if extra and extra not in ids:
                ids.append(extra)
                names.append("")
        data: dict[str, Any] = {
            "id": original or "",
            "label": req.f("label"),
            "queries": req.f("queries"),
            "category_ids": ids,
            "category_names": names,
            "profile": req.f("profile", "allgemein"),
            "price_min_eur": req.f("price_min_eur"),
            "price_max_eur": req.f("price_max_eur"),
            "buying_options": req.flist("buying_options"),
            "auction_ends_within_hours": req.f("auction_ends_within_hours", "24"),
            "conditions": req.flist("conditions"),
            "ends_on": req.f("ends_on"),
            "pickup_radius_km": req.f("pickup_radius_km"),
            "max_results": req.f("max_results", "100"),
            "detail_candidates": req.f("detail_candidates", "10"),
            "enabled": bool(req.f("enabled")),
            "require_known_brand": bool(req.f("require_known_brand")),
            "extra_excludes": req.f("extra_excludes"),
            "notes": req.f("notes"),
        }
        errors: dict[str, str] = {}
        if not data["buying_options"]:
            errors["buying_options"] = "Mindestens ein Angebotsformat wählen."
        if not data["conditions"]:
            errors["conditions"] = "Mindestens einen Zustand wählen."
        if data["profile"] not in self.config.prefilter.profiles:
            errors["profile"] = "Unbekanntes Filterprofil."
        try:
            spec = spec_from_dict(data)
        except TaskError as exc:
            errors.update(exc.errors)
        if errors:
            return self.page_task_form(req, original, values=_form_values(data), errors=errors)
        try:
            upsert_task(self.config, spec, original_id=original)
        except TaskError as exc:
            return self.page_task_form(req, original, values=_form_values(data), errors=exc.errors)
        return redirect("/tasks?msg=saved")

    # ----------------------------------------------------------------- Vorschau

    def page_preview(self, req: Request, tid: str) -> Response:
        spec = self._task(tid)
        if not spec:
            return redirect("/tasks")
        calls = max(1, len(spec.category_ids)) * len(spec.queries) * len(spec.buying_options)
        head = (f"<h2 style='margin-top:0'>{h(spec.label)}</h2><p class='muted small'>Live-Suche ohne Detailabruf – "
                f"verbraucht ca. {calls} API-Calls. Es wird nichts gespeichert.</p>")
        back = (f'<a class="iconbtn" href="/tasks/{h(spec.id)}/edit" aria-label="Bearbeiten" title="Bearbeiten">'
                f'{ICON_EDIT}</a>')
        try:
            client = self._client()
        except ConfigError as exc:
            body = head + f"<div class='notice'>{h(str(exc))}</div><a class='btn' href='/tasks'>Zurück</a>"
            return self._page("Vorschau", body, active="tasks", actions=back)
        try:
            found = run_search(client, spec, country=self.config.country,
                               zip_code=None if self.config.zip_is_placeholder else self.config.zip_code)
        except EbayApiError as exc:
            body = head + f"<div class='error'>Suche fehlgeschlagen: {h(str(exc))}</div><a class='btn' href='/tasks'>Zurück</a>"
            return self._page("Vorschau", body, active="tasks", actions=back)
        result = prefilter(found, spec, self.config.prefilter)
        chosen = {id(i) for i in select_candidates(result.kept, spec.detail_candidates)}
        reasons: dict[str, list[dict[str, Any]]] = {}
        for r in result.rejected:
            reasons.setdefault(r["reason"], []).append(r)

        kept_cards = "".join(_summary_card(i, id(i) in chosen) for i in result.kept)
        rej_html = "".join(
            f"<details class='card' style='padding:10px 14px;margin-bottom:8px'><summary><b>{h(REASON_LABELS.get(k, k))}</b> "
            f"<span class='muted'>({len(v)})</span></summary><ul class='small'>"
            + "".join(f"<li><a href='{h(x.get('ebay_url') or '#')}' target='_blank' rel='noopener noreferrer'>{h(x.get('title') or '')}</a>"
                      f" <span class='muted'>{eur(x.get('price_eur'))} · {h(x.get('detail') or '')}</span></li>" for x in v)
            + "</ul></details>"
            for k, v in sorted(reasons.items(), key=lambda kv: -len(kv[1]))
        )
        body = f"""{head}
<div class="stats">
  <div class="card stat"><div class="small muted">Treffer</div><div class="v">{len(found)}</div></div>
  <div class="card stat"><div class="small muted">nach Filter</div><div class="v">{len(result.kept)}</div></div>
  <div class="card stat"><div class="small muted">an die KI</div><div class="v">{len(chosen)}</div></div>
</div>
<div class="actions" style="margin-bottom:12px"><a class="btn" href="/tasks/{h(spec.id)}/edit">Bearbeiten</a><a class="btn" href="/tasks">Zurück</a></div>
<h2>Durch den Filter gekommen</h2>
{('<div class="grid three">' + kept_cards + '</div>') if kept_cards else '<div class="card empty">Kein Treffer hat den Vorfilter überstanden.</div>'}
<h2>Aussortiert ({len(result.rejected)})</h2>
{rej_html or '<p class="muted">Nichts aussortiert.</p>'}"""
        return self._page("Vorschau", body, active="tasks", actions=back)

    def _client(self) -> Any:
        if self.client_factory:
            return self.client_factory()
        from .api import EbayClient

        try:
            creds = load_credentials(self.config.root)
        except ConfigError as exc:
            raise ConfigError("Nicht möglich: API-Schlüssel fehlen noch (.env).") from exc
        return EbayClient(self.config, creds)

    # ----------------------------------------------------------------- Status

    def page_status(self, req: Request) -> Response:
        cfg = self.config
        usage = read_json(cfg.cache_dir / "api_usage.json", default={}) or {}
        if usage.get("date") != date.today().isoformat():
            usage = {}
        run = latest_run(cfg) or {}
        ana = read_json(cfg.cache_dir / "last_analysis.json", default={}) or {}
        tasks = load_tasks(cfg)
        est = sum(t.estimated_calls() for t in tasks if t.is_active())
        limit = cfg.api.daily_call_limit
        calls = int(usage.get("api_calls", 0))
        pct = min(100, round(100 * calls / limit)) if limit else 0
        est_pct = min(100, round(100 * est / limit)) if limit else 0
        log_tail = _tail(cfg.logs_dir / "ebay_scraper.log", 60)

        checks = self._checks()
        checks_html = "".join(
            f'<div class="check"><span class="sdot {h(c.level)}"></span><div><b>{h(c.title)}</b>'
            + (f'<span class="d">{h(c.detail)}</span>' if c.detail else "") + "</div></div>" for c in checks)

        def kv(rows: list[tuple[str, str]]) -> str:
            return "<dl class='kv'>" + "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows) + "</dl>"

        ok_badge, bad_badge = '<span class="b good">ok</span>', '<span class="b bad">fehlgeschlagen</span>'
        run_html = "<p class='muted small'>Noch kein Abruf.</p>"
        if run:
            fin = parse_iso(run.get("finished_at"))
            rows = [("Zeit", h(_when(fin)) if fin else "–"),
                    ("Ergebnis", bad_badge if run.get("status") == "error" else ok_badge),
                    ("Kandidaten", str(run.get("candidates", "–"))), ("API-Calls", str(run.get("api_calls", "–")))]
            if run.get("message"):
                rows.append(("Meldung", h(str(run["message"]))))
            if run.get("errors"):
                rows.append(("Teilfehler", str(len(run["errors"]))))
            if run.get("dry_run"):
                rows.append(("Modus", "Probelauf (Mock)"))
            run_html = kv(rows)

        ana_html = "<p class='muted small'>Noch keine Analyse.</p>"
        if ana:
            fin = parse_iso(ana.get("finished_at"))
            state = {"ok": ok_badge, "error": bad_badge,
                     "nothing": '<span class="b">nichts zu tun</span>'}.get(str(ana.get("status")), "–")
            rows = [("Zeit", h(_when(fin)) if fin else "–"), ("Ergebnis", state)]
            if ana.get("days_ok"):
                rows.append(("Tage", h(", ".join(de_date(d) for d in ana["days_ok"]))))
            if ana.get("duration_seconds"):
                dur = f"{float(ana['duration_seconds']) / 60:.1f} Min."
                if ana.get("num_turns"):
                    dur += f" · {ana['num_turns']} Runden"
                rows.append(("Dauer", dur))
            if ana.get("status") == "error" and ana.get("message"):
                rows.append(("Meldung", h(str(ana["message"])[:400])))
            ana_html = kv(rows)

        zip_txt = "–" if cfg.zip_is_placeholder else h(cfg.zip_code)
        plan = kv([("18:00", "aufräumen → abrufen → KI-Analyse"), ("21:00", "Wächter: meldet, wenn etwas fehlt"),
                   ("Umgebung", f"{h(cfg.api.environment)} · {h(cfg.api.marketplace_id)} · PLZ {zip_txt}")])
        body = f"""<div class="card checks" style="margin-bottom:12px">{checks_html}</div>
<div class="grid">
 <div class="card stat"><div class="small muted">API-Calls heute</div>
   <div class="v">{num(calls)} <span class="small muted">/ {num(limit)}</span></div>
   <div class="meter"><i style="width:{max(pct, 1)}%"></i></div>
   <div class="small muted">Geschätzt pro Lauf: {est} Calls ({est_pct} % des Tageslimits) ·
   Token-Anfragen: {usage.get('token_requests', 0)} / {cfg.api.daily_token_limit}</div></div>
 <div class="card stat"><div class="small muted">Letzter Abruf</div>{run_html}</div>
 <div class="card stat"><div class="small muted">Letzte KI-Analyse (Claude-CLI)</div>{ana_html}</div>
 <div class="card stat"><div class="small muted">Zeitplan (Cron, Europe/Berlin)</div>{plan}</div>
</div>
<h2>Log (letzte Zeilen)</h2>
<pre class="log">{h(log_tail) or 'Noch keine Log-Einträge.'}</pre>"""
        return self._page("Status", body, active="status", banner=False)


# --------------------------------------------------------------------------- Bausteine


def _when(dt: datetime) -> str:
    local = dt.astimezone()
    d = (date.today() - local.date()).days
    prefix = {0: "heute", 1: "gestern"}.get(d, f"{local:%d.%m.}")
    return f"{prefix} {local:%H:%M}"


def _day_label(d: str) -> str:
    try:
        dd = date.fromisoformat(d)
    except ValueError:
        return d
    delta = (date.today() - dd).days
    prefix = {0: "Heute", 1: "Gestern"}.get(delta)
    wd = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"][dd.weekday()]
    return f"{prefix}, {dd:%d.%m.}" if prefix else f"{wd}, {dd:%d.%m.%Y}"


def _sort_offers(offers: list[Offer], sort: str) -> list[Offer]:
    inf = float("inf")
    if sort == "price":
        return sorted(offers, key=lambda o: o.total_eur if o.total_eur is not None else inf)
    if sort == "unit":
        return sorted(offers, key=lambda o: (o.unit_value is None, o.unit_value or 0,
                                             o.total_eur if o.total_eur is not None else inf))
    if sort == "ends":
        return sorted(offers, key=lambda o: (parse_iso(o.ends_at) or datetime.max.replace(tzinfo=timezone.utc)))
    if offers and offers[0].kind == "gem":
        return sorted(offers, key=lambda o: (o.rank is None, o.rank or 0))
    return sorted(offers, key=lambda o: (o.unit_value is None, o.unit_value or 0,
                                         o.total_eur if o.total_eur is not None else inf))


def _empty_text(tab: str, data: dict[str, list[Offer]]) -> str:
    if tab == "gems":
        if data["inbox"]:
            return "Für diesen Tag gibt es noch keine KI-Analyse. Sie läuft um 19:00 – bis dahin unter „Neu“ stöbern."
        return "Keine Empfehlungen für diesen Tag."
    if tab == "inbox":
        return "Keine unanalysierten Angebote – die KI hat alles verarbeitet."
    return "Nichts aussortiert."


def _ext_link(url: str, inner: str, cls: str = "") -> str:
    return f'<a href="{h(url)}" target="_blank" rel="noopener noreferrer" class="{cls}">{inner}</a>'


def _chip(label: str, value: str, cls: str = "") -> str:
    return f'<span class="b {cls}"><span class="k">{h(label)}</span>{h(value)}</span>'


def _hint_class(hint: dict[str, Any]) -> str:
    return {"bad": "bad", "warn": "warn"}.get(str(hint.get("flag") or ""), "")


def _offer_card(o: Offer, tasks: dict[str, SearchSpec], *, show_task: bool = True) -> str:
    """Angebotskarte. Aufbau (für alle Produktarten gleich):

    1. Status-Chips: Rang, Urteil, Auktion/Endzeit, neu, Preissenkung
    2. Titel + KI-Kurzfazit
    3. Preis (+ Preis je Einheit, falls vorhanden)
    4. Eigenschafts-Chips: von der KI gewählt (farbig bewertet) bzw. Vorauswertung (neutral/Warnung)
    5. Rahmen-Chips: Gutschein, Rücknahme, Händler/Privat
    """
    img = (f'<img src="{h(o.image)}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer" onerror="this.remove()">'
           if o.image else '<span class="ph">kein Bild</span>')
    top: list[str] = []
    if o.rank:
        top.append(f'<span class="b acc">#{o.rank}</span>')
    if o.verdict:
        top.append(f'<span class="b {"good" if o.verdict == "kaufen" else "warn"}">{h(o.verdict)}</span>')
    if o.kind == "rejected" and o.category:
        top.append(f'<span class="b bad">{h(CATEGORY_LABELS.get(o.category, o.category))}</span>')
    if o.is_auction:
        txt, cls = ends_text(o.ends_at)
        top.append(f'<span class="b {cls}">Auktion{" · " + h(txt) if txt else ""}</span>')
    if o.first_seen and o.first_seen == o.day:
        top.append('<span class="b">neu</span>')
    if len(o.price_history) >= 2:
        prev, cur = o.price_history[-2].get("total_eur"), o.price_history[-1].get("total_eur")
        if prev and cur and cur < prev - 0.005:
            top.append(f'<span class="b good">↓ vorher {eur(prev)}</span>')

    # Eigenschaften: KI-Attribute haben Vorrang, sonst Vorauswertung
    props: list[str] = []
    if o.attributes:
        props = [_chip(a["label"], a["value"], RATING_CLASS.get(a["rating"], "")) for a in o.attributes[:MAX_CHIPS]]
    elif o.hints:
        ordered = sorted(o.hints, key=lambda x: 0 if x.get("flag") else 1)
        props = [_chip(x.get("label", ""), str(x.get("display", "")), _hint_class(x)) for x in ordered[:MAX_CHIPS]]

    frame: list[str] = []
    if o.coupon and o.coupon.get("amount_eur"):
        frame.append(f'<span class="b good">Gutschein −{eur(o.coupon["amount_eur"])}</span>')
    if o.returns_accepted is False:
        frame.append('<span class="b line">keine Rücknahme</span>')
    if o.seller_type:
        frame.append(f'<span class="b line">{"Händler" if o.seller_type == "BUSINESS" else "privat"}</span>')
    for risk in o.risks[:2]:
        frame.append(f'<span class="b line">⚠ {h(risk)}</span>')

    price_line = f"<strong>{eur(o.total_eur)}</strong>"
    if o.unit_price:
        price_line += f' <span class="muted small">{unit_text(o.unit_price)}</span>'
    if o.market_delta is not None:
        price_line += " " + delta_html(o.market_delta)
    if o.kind == "inbox" and o.price_eur is not None:
        ship = "Versand ?" if o.shipping_eur is None else ("versandkostenfrei" if o.shipping_eur == 0 else f"+ {eur(o.shipping_eur)} Versand")
        price_line += f' <span class="muted small">({eur(o.price_eur)} {ship})</span>'
    task_label = tasks[o.search_id].label if o.search_id in tasks else (o.search_id or "")

    more = ""
    if o.kind == "gem" and (o.reasoning or o.attributes or o.risks):
        rows = "".join(f'<dt>{h(a["label"])}</dt><dd class="{RATING_CLASS.get(a["rating"], "")}">{h(a["value"])}'
                       f'{(" – " + h(a["note"])) if a.get("note") else ""}</dd>' for a in o.attributes)
        score = f'<span class="muted" style="margin-left:6px">· Score {o.score}</span>' if o.score is not None else ""
        more = (f'<details class="more wide"><summary>Begründung &amp; Eigenschaften{score}</summary>'
                f'<p>{h(o.reasoning or "")}</p>'
                + (f'<dl class="kv">{rows}</dl>' if rows else "")
                + (f'<p class="small"><b>Risiken:</b> {h(", ".join(o.risks))}</p>' if o.risks else "")
                + "</details>")
    elif o.kind == "inbox" and len(o.hints) > MAX_CHIPS:
        rows = "".join(f'<dt>{h(x.get("label", ""))}</dt><dd class="{_hint_class(x)}">{h(str(x.get("display", "")))}</dd>'
                       for x in o.hints)
        more = (f'<details class="more wide"><summary>Alle erkannten Eigenschaften</summary><dl class="kv">{rows}</dl>'
                '<p class="small muted">Automatisch aus Beschreibung/Merkmalen gelesen – noch nicht von der KI geprüft.</p></details>')
    elif o.kind == "rejected" and o.reason:
        more = f'<p class="wide small" style="margin:0"><b>Grund:</b> {h(o.reason)}</p>'

    headline = f'<p class="headline">{h(o.headline)}</p>' if o.headline else ""
    task_html = f'<div class="small muted">{h(task_label)}</div>' if show_task and task_label else ""
    return f"""<article class="card offer">
{_ext_link(o.ebay_url, img, "thumb")}
<div class="body">
 <div class="badges" style="margin:0 0 4px">{''.join(top)}</div>
 <h3>{_ext_link(o.ebay_url, h(o.title))}</h3>
 {headline}
 <div class="price">{price_line}</div>
 {task_html}
 <div class="badges">{''.join(props)}</div>
 {('<div class="badges">' + ''.join(frame) + '</div>') if frame else ''}
</div>
{more}
{_ext_link(o.ebay_url, "Bei eBay ansehen ↗", "btn block wide")}
</article>"""


def _offer_row(o: Offer, tasks: dict[str, SearchSpec], *, show_task: bool = True) -> str:
    """Kompakte Listenzeile – die ganze Zeile ist der Link zu eBay.

    Zeile 1: Bild | Titel (einzeilig)                     | Gesamtpreis
    Zeile 2:      | Rang · Urteil · Auktion · Eigenschaften | Preis je Einheit / Versand
    """
    img = (f'<img src="{h(o.image)}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer" onerror="this.remove()">'
           if o.image else "")
    meta: list[str] = []
    if o.rank:
        meta.append(f'<span class="rank {h(o.verdict or "")}" title="Rang {o.rank}{" – " + h(o.verdict) if o.verdict else ""}">'
                    f'{o.rank}</span>')
    if o.verdict:
        meta.append(f'<span class="v-{h(o.verdict)}">{h(o.verdict)}</span>')
    if o.kind == "rejected" and o.category:
        meta.append(f'<span class="t-bad">{h(CATEGORY_LABELS.get(o.category, o.category))}</span>')
    if o.market_delta is not None and o.kind != "rejected":
        meta.append(delta_html(o.market_delta, compact=True))
    if o.is_auction:
        txt, cls = ends_short(o.ends_at)
        meta.append(f'<span class="t-{cls or "muted"}">⏱ {h(txt) or "Auktion"}</span>')
    if o.kind == "rejected" and o.reason:
        meta.append(f'<span class="reason">{h(o.reason)}</span>')
    elif o.attributes:
        for a in o.attributes[:ROW_PROPS]:
            meta.append(f'<span class="dot {RATING_CLASS.get(a["rating"], "")}">{h(a["label"])} <b>{h(a["value"])}</b></span>')
    elif o.hints:
        for x in sorted(o.hints, key=lambda x: 0 if x.get("flag") else 1)[:ROW_PROPS]:
            meta.append(f'<span class="dot {_hint_class(x)}">{h(x.get("label", ""))} <b>{h(str(x.get("display", "")))}</b></span>')
    if o.coupon and o.coupon.get("amount_eur"):
        meta.append(f'<span class="t-good">−{eur(o.coupon["amount_eur"])} Gutschein</span>')

    sub = ""
    if o.unit_price:
        sub = unit_text(o.unit_price)
    elif o.kind == "inbox" and o.shipping_eur is not None:
        sub = "inkl. Versand" if o.shipping_eur == 0 else f"+{eur(o.shipping_eur)} Vers."
    drop = ""
    if len(o.price_history) >= 2:
        prev, cur = o.price_history[-2].get("total_eur"), o.price_history[-1].get("total_eur")
        if prev and cur and cur < prev - 0.005:
            drop = f'<span class="t-good" title="vorher {eur(prev)}">↓</span> '
    title_extra = ""
    if show_task and o.search_id:
        title_extra = f'<span class="rtask">{h(tasks[o.search_id].label if o.search_id in tasks else o.search_id)}</span>'
    return (f'<a class="row" href="{h(o.ebay_url)}" target="_blank" rel="noopener noreferrer">'
            f'<span class="rimg">{img}</span>'
            f'<span class="rt">{h(o.title)}</span>'
            f'<span class="rp">{drop}{eur(o.total_eur)}</span>'
            f'<span class="rm">{title_extra}{"".join(meta)}</span>'
            f'<span class="rs">{sub}</span></a>')


def _summary_card(item: dict[str, Any], chosen: bool) -> str:
    url = item.get("itemWebUrl") or "#"
    img_url = (item.get("image") or {}).get("imageUrl")
    img = (f'<img src="{h(img_url)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.remove()">' if img_url
           else '<span class="ph">kein Bild</span>')
    price, ship, total = summary_price(item), summary_shipping(item), summary_total(item)
    badges = []
    if chosen:
        badges.append('<span class="b acc">geht an die KI</span>')
    if is_auction(item):
        txt, cls = ends_text(item.get("itemEndDate"))
        badges.append(f'<span class="b {cls}">Auktion{" · " + h(txt) if txt else ""}</span>')
    if item.get("condition"):
        badges.append(f'<span class="b">{h(item["condition"])}</span>')
    if item.get("_brand"):
        badges.append(f'<span class="b">{h(item["_brand"])}</span>')
    ship_txt = "Versand ?" if ship is None else ("versandkostenfrei" if ship == 0 else f"+ {eur(ship)} Versand")
    return f"""<article class="card offer">
{_ext_link(url, img, "thumb")}
<div class="body">
 <h3>{_ext_link(url, h(item.get('title') or ''))}</h3>
 <div class="price"><strong>{eur(total)}</strong> <span class="muted small">{eur(price)} {ship_txt}</span></div>
 <div class="badges">{''.join(badges)}</div>
</div>
</article>"""


def _trend_html(trend: float | None, suffix: str) -> str:
    if trend is None:
        return ""
    cls = "t-good" if trend <= -3 else "t-warn" if trend >= 3 else "t-muted"
    sign = "−" if trend < 0 else "+"
    return f'<span class="{cls}">{sign}{abs(trend):.0f} %{suffix}</span>'


def _task_row(t: SearchSpec, config: Config, market: MarketStore) -> str:
    """Eine Zeile je Suchauftrag: Zustand, Name, Eckdaten, Marktpreis-Verlauf – Tippen öffnet die Bearbeitung."""
    cats = ", ".join(t.category_label(i) for i in range(len(t.category_ids))) or "alle Kategorien"
    lo, hi = t.price_min_eur, t.price_max_eur
    if lo is None and hi is None:
        price = ""
    elif hi is None:
        price = f"ab {eur(lo, digits=0)}"
    elif lo is None:
        price = f"bis {eur(hi, digits=0)}"
    else:
        price = f"{eur(lo, digits=0)}–{eur(hi, digits=0)}"
    if t.is_expired():
        state, state_txt = "bad", f"abgelaufen am {de_date(t.ends_on)}"
    elif not t.enabled:
        state, state_txt = "off", "pausiert"
    else:
        state, state_txt = "ok", (f"bis {de_date(t.ends_on)}" if t.ends_on else "")
    parts = [", ".join(f"„{q}“" for q in t.queries), cats]
    if price:
        parts.append(price)
    if t.pickup_radius_km:
        parts.append(f"Abholung ≤ {t.pickup_radius_km} km")
    if state_txt:
        parts.append(state_txt)
    hist = market.history(t.id, last=30)
    stat = ""
    if hist:
        last = hist[-1]
        spark_label = (f"Median-Verlauf {t.label}: {eur(hist[0]['median_eur'], digits=0)} → "
                       f"{eur(last['median_eur'], digits=0)} ({len(hist)} Tage)")
        stat = (f'<span class="jstat">{sparkline([e["median_eur"] for e in hist], label=spark_label)}'
                f'<span>Median <b>{eur(last["median_eur"], digits=0)}</b></span>'
                f'{_trend_html(market.trend_pct(t.id), " / 30 T.")}'
                f'<span>{last.get("count", "?")} Angebote</span></span>')
    label = h(t.label)
    return f"""<div class="jrow">
 <a class="jmain" href="/tasks/{h(t.id)}/edit">
  <span class="jtop"><span class="sdot {state}" title="{h(state_txt or 'aktiv')}"></span><span class="jt">{label}</span></span>
  <span class="jm">{h(" · ".join(parts))}</span>
  {stat}
 </a>
 <a class="iconbtn" href="/tasks/{h(t.id)}/edit" aria-label="{label} bearbeiten" title="Bearbeiten">{ICON_EDIT}</a>
 <form method="post" action="/tasks/{h(t.id)}/delete" onsubmit="return confirm('Suchauftrag „{label}“ wirklich löschen?')">
  <button class="iconbtn danger" aria-label="{label} löschen" title="Löschen">{ICON_TRASH}</button></form>
</div>"""


def _market_tile(market: MarketStore, task_id: str) -> str:
    hist = market.history(task_id, last=60)
    if not hist:
        return ""
    last = hist[-1]
    unit = ""
    if last.get("unit_median"):
        unit_name = str(last.get("unit", "")).removeprefix("€/")
        unit = f" · {eur(last['unit_median'])}/{h(unit_name)}"
    label = f"Median-Verlauf über {len(hist)} Tage, aktuell {eur(last['median_eur'])}"
    trend = _trend_html(market.trend_pct(task_id), " in 30 Tagen") or "noch kein Verlauf"
    return f"""<div class="card markettile" style="margin-bottom:14px">
 <div class="small muted lbl">Vergleichspreis (Median)</div>
 {sparkline([e["median_eur"] for e in hist], label=label, width=140, height=44)}
 <div class="v">{eur(last["median_eur"])}<span class="small muted" style="font-weight:500">{unit}</span></div>
 <div class="small muted d">{trend} · unteres Quartil {eur(last.get("p25_eur"))} · {last.get("count", "?")} Angebote nach Vorfilter am {de_date(last["date"])}</div>
</div>"""


def _form_values(data: dict[str, Any]) -> dict[str, Any]:
    """Formulardaten für die erneute Anzeige nach einem Fehler."""
    v = dict(data)
    v["queries"] = [q for q in re.split(r"[\n,;]", str(data.get("queries") or "")) if q.strip()]
    v["extra_excludes"] = [x for x in re.split(r"[\n,;]", str(data.get("extra_excludes") or "")) if x.strip()]
    return v


def _task_form(v: dict[str, Any], errors: dict[str, str], *, original_id: str | None, config: Config) -> str:
    def val(name: str) -> str:
        x = v.get(name)
        if x is None:
            return ""
        if isinstance(x, float):
            return f"{x:g}"
        return h(str(x))

    def err(name: str) -> str:
        return f'<span class="ferr">{h(errors[name])}</span>' if name in errors else ""

    def checked(cond: bool) -> str:
        return " checked" if cond else ""

    ids = list(v.get("category_ids") or [])
    names = list(v.get("category_names") or []) + [""] * len(ids)
    chosen = "".join(
        f'<span class="chip-sel">{h(names[i] or "Kategorie " + cid)} <button type="button" aria-label="Kategorie entfernen">×</button>'
        f'<input type="hidden" name="category_ids" value="{h(cid)}"><input type="hidden" name="category_names" value="{h(names[i])}"></span>'
        for i, cid in enumerate(ids))
    profiles = config.prefilter.profiles
    current_profile = v.get("profile") or "allgemein"
    prof_opts = "".join(f'<option value="{h(k)}"{" selected" if k == current_profile else ""}>{h(p.label)}</option>'
                        for k, p in profiles.items())
    prof_help = "".join(f"<br><b>{h(p.label)}:</b> {h(p.description)}" for p in profiles.values() if p.description)
    opts = v.get("buying_options") or []
    conds = v.get("conditions") or []
    cond_pills = "".join(
        f'<label class="pill"><input type="checkbox" name="conditions" value="{k}"{checked(k in conds)}>{lbl}</label>'
        for k, lbl in CONDITION_LABELS.items())
    general_err = '<div class="error">Bitte die markierten Felder prüfen.</div>' if errors else ""
    unknown = {k: e for k, e in errors.items() if k in ("id",)}
    if unknown:
        general_err = f'<div class="error">{h("; ".join(unknown.values()))}</div>'

    zip_hint = ("<b>Achtung:</b> location.zip in config.yaml ist noch nicht gesetzt – ohne PLZ wird der Radius ignoriert."
                if config.zip_is_placeholder else f"Um deine PLZ {h(config.zip_code)}.")
    return f"""{general_err}
<form class="stack" method="post" action="/tasks/save" novalidate>
<input type="hidden" name="original_id" value="{h(original_id or '')}">
<label class="pill" style="align-self:flex-start"><input type="checkbox" name="enabled" value="1"{checked(bool(v.get('enabled', True)))}>Aktiv – wird täglich gesucht</label>
<fieldset><legend>Was suchst du?</legend>
 <label class="f">Name {err('label')}<input name="label" value="{val('label')}" placeholder="z. B. Waschmaschine bis 400 €" maxlength="80" autocomplete="off"></label>
 <label class="f">Suchbegriffe {err('queries')}
  <span class="hint">Eine Variante pro Zeile – die Treffer werden zusammengeführt. Alle Wörter einer Zeile müssen vorkommen.</span>
  <textarea name="queries" rows="3" placeholder="4tb hdd sata&#10;waschmaschine 8kg&#10;golf 7 tsi" autocapitalize="off" spellcheck="false">{h(chr(10).join(v.get('queries') or []))}</textarea></label>
 <div class="f" style="display:flex;flex-direction:column;gap:6px"><b style="font-size:15px">Kategorien</b> {err('category_ids')}
  <span class="hint">Leer = alle Kategorien. Suche nach einem Begriff und tippe auf einen Vorschlag (mehrere möglich).</span>
  <div class="catpick" data-catpick>
   <div class="cat-chosen">{chosen}</div>
   <div class="searchrow"><input type="search" class="cat-q" placeholder="z. B. Waschmaschine" aria-label="Kategorie suchen" autocomplete="off">
    <button type="button" class="btn cat-go">Suchen</button></div>
   <div class="catres" role="list"></div>
  </div>
 </div>
</fieldset>
<fieldset><legend>Preis (Artikelpreis ohne Versand)</legend>
 <div class="row2">
  <label class="f">von € {err('price_min_eur')}<input name="price_min_eur" inputmode="decimal" value="{val('price_min_eur')}" placeholder="0"></label>
  <label class="f">bis € {err('price_max_eur')}<input name="price_max_eur" inputmode="decimal" value="{val('price_max_eur')}" placeholder="beliebig"></label>
 </div>
 <span class="hint">Tipp: Eine Untergrenze hält Zubehör (Kabel, Hüllen, Ersatzteile) aus den günstigsten Treffern.</span>
</fieldset>
<fieldset><legend>Angebotsformat &amp; Zustand</legend>
 {err('buying_options')}
 <div class="pills">
  <label class="pill"><input type="checkbox" name="buying_options" value="FIXED_PRICE"{checked('FIXED_PRICE' in opts)}>Sofort-Kaufen</label>
  <label class="pill"><input type="checkbox" name="buying_options" value="AUCTION"{checked('AUCTION' in opts)}>Auktionen</label>
 </div>
 <label class="f">Auktionen nur, wenn sie enden innerhalb von … Stunden {err('auction_ends_within_hours')}
  <input name="auction_ends_within_hours" inputmode="numeric" value="{val('auction_ends_within_hours')}"></label>
 {err('conditions')}
 <div class="pills">{cond_pills}</div>
 <span class="hint">Defekte Ware und Ersatzteile werden immer aussortiert.</span>
</fieldset>
<fieldset><legend>Abholung &amp; Laufzeit</legend>
 <label class="f">Nur Abholung im Umkreis von … km {err('pickup_radius_km')}
  <span class="hint">Leer = Versand deutschlandweit. Sinnvoll für Großes wie Waschmaschine oder Auto. {zip_hint}</span>
  <input name="pickup_radius_km" inputmode="numeric" value="{val('pickup_radius_km')}" placeholder="z. B. 50"></label>
 <label class="f">Suchen bis einschließlich {err('ends_on')}<span class="hint">Leer = unbegrenzt. Danach pausiert der Auftrag automatisch.</span>
  <input type="date" name="ends_on" value="{val('ends_on')}"></label>
</fieldset>
<fieldset><legend>Hinweise für die KI</legend>
 <label class="f"><span class="hint">Worauf soll die Analyse achten? Die KI wählt dazu passende Eigenschaften
  (z. B. „unter 150.000 km, unfallfrei“ oder „mind. Effizienzklasse B“ oder „nur CMR, SMART prüfen“).</span>
  <textarea name="notes" rows="3" maxlength="1000">{val('notes')}</textarea></label>
</fieldset>
<fieldset><details class="adv"{' open' if any(k in errors for k in ('max_results', 'detail_candidates', 'profile')) else ''}><summary>Erweitert</summary>
 <div style="display:flex;flex-direction:column;gap:12px">
 <label class="f">Filterprofil {err('profile')}<select name="profile">{prof_opts}</select>
  <span class="hint">Regeln, die vor der KI offensichtlichen Müll aussortieren.{prof_help}</span></label>
 <div class="row2">
  <label class="f">Treffer betrachten {err('max_results')}<span class="hint">günstigste N (1–200)</span>
   <input name="max_results" inputmode="numeric" value="{val('max_results')}"></label>
  <label class="f">An die KI {err('detail_candidates')}<span class="hint">Detailabrufe (1–50)</span>
   <input name="detail_candidates" inputmode="numeric" value="{val('detail_candidates')}"></label>
 </div>
 <label class="f">Kategorie-IDs von Hand<span class="hint">zusätzlich zur Auswahl oben, mehrere mit Komma (z. B. 56083)</span>
  <input name="category_custom" inputmode="numeric" value="" placeholder="z. B. 56083"></label>
 <label class="f">Zusätzliche Ausschlusswörter<span class="hint">Komma-getrennt, z. B. „Laptop, Hülle“</span>
  <input name="extra_excludes" value="{h(', '.join(v.get('extra_excludes') or []))}" autocapitalize="off"></label>
 <div class="pills">
  <label class="pill"><input type="checkbox" name="require_known_brand" value="1"{checked(bool(v.get('require_known_brand', True)))}>Nur bekannte Marken</label>
 </div>
 <span class="hint">„Nur bekannte Marken“ wirkt nur bei Profilen mit Markenliste (z. B. Festplatten).</span>
 </div></details></fieldset>
<div class="sticky-actions"><a class="btn" href="/tasks">Abbrechen</a><button class="btn primary" type="submit">Speichern</button></div>
</form>"""


def _tail(path: Path, lines: int) -> str:
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 64 * 1024))
            data = fh.read().decode("utf-8", "replace")
    except OSError:
        return ""
    return "\n".join(data.splitlines()[-lines:])


# --------------------------------------------------------------------------- Server


def make_handler(app: WebApp) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = APP_NAME
        sys_version = ""

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_HEAD(self) -> None:  # noqa: N802
            self._dispatch("GET", head=True)

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def _dispatch(self, method: str, head: bool = False) -> None:
            parts = urlsplit(self.path)
            form: dict[str, list[str]] = {}
            if method == "POST":
                length = int(self.headers.get("Content-Length") or 0)
                if length > 200_000:
                    self.send_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                    return
                raw = self.rfile.read(length).decode("utf-8", "replace")
                form = parse_qs(raw, keep_blank_values=True)
            req = Request(method, parts.path, parse_qs(parts.query), form,
                          {k.lower(): v for k, v in self.headers.items()})
            resp = app.handle(req)
            self.send_response(resp.status)
            headers = {
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "X-Frame-Options": "DENY",
                "Content-Security-Policy": ("default-src 'self'; img-src 'self' https://*.ebayimg.com data:; "
                                            "style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                                            "connect-src 'self'; form-action 'self'; frame-ancestors 'none'"),
                "Cache-Control": "no-store",
                **resp.headers,
                "Content-Length": str(len(resp.body)),
            }
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            if not head:
                self.wfile.write(resp.body)

        def log_message(self, fmt: str, *args: Any) -> None:
            log.debug("web %s - %s", self.address_string(), fmt % args)

    return Handler


class _Server(ThreadingHTTPServer):
    # Unter Windows erlaubt SO_REUSEADDR einen zweiten Server auf demselben Port (still!) –
    # dort deshalb aus, damit ein belegter Port als Fehler auffällt. Unter Linux harmlos und nützlich.
    allow_reuse_address = os.name != "nt"


def serve(app: WebApp, host: str, port: int) -> None:
    httpd = _Server((host, port), make_handler(app))
    httpd.daemon_threads = True
    shown = "localhost" if host in ("0.0.0.0", "::") else host
    log.info("%s läuft auf http://%s:%d/ (Strg+C beendet)", APP_NAME, shown, port)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
