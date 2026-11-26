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
.top-inner{max-width:1100px;margin:0 auto;display:flex;align-items:center;gap:8px;min-height:56px;min-width:0}
.brand{font-weight:700;text-decoration:none;color:var(--text);white-space:nowrap;font-size:17px}
.brand span{color:var(--accent)}
nav.main{display:flex;gap:4px;margin-left:auto;overflow-x:auto;scrollbar-width:none}
nav.main a{padding:10px 10px;border-radius:10px;text-decoration:none;color:var(--muted);font-weight:600;white-space:nowrap;
min-height:44px;display:flex;align-items:center}
nav.main a.on{background:var(--chip);color:var(--text)}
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
.pagehead{display:flex;align-items:center;justify-content:space-between;gap:12px;margin:4px 0 12px}
.pagehead h1{margin:0}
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


def layout(title: str, body: str, *, active: str = "", flash: str = "", demo: bool = False) -> str:
    nav = "".join(
        f'<a href="{href}" class="{"on" if key == active else ""}">{label}</a>'
        for key, href, label in (("offers", "/", "Angebote"), ("tasks", "/tasks", "Suchen"), ("status", "/status", "Status"))
    )
    flash_html = f'<div class="flash" role="status">{h(flash)}</div>' if flash else ""
    demo_html = ('<div class="notice"><b>Demo-Modus:</b> gemockte Daten, keine echten eBay-Aufrufe.</div>'
                 if demo else "")
    return f"""<!doctype html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#1d5fd6">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="referrer" content="no-referrer">
<title>{h(title)} · {APP_NAME}</title>
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<link rel="manifest" href="/manifest.webmanifest">
<style>{CSS}</style></head>
<body><header class="top"><div class="top-inner"><a class="brand" href="/">eBay-<span>Radar</span></a><nav class="main">{nav}</nav></div></header>
<main>{demo_html}{flash_html}{body}</main>
<footer>{APP_NAME} · Daten über die offizielle eBay Browse API</footer>
<script>{JS}</script></body></html>"""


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
        return html_response(layout("Nicht gefunden", '<div class="empty">Seite nicht gefunden. <a href="/">Zur Übersicht</a></div>',
                                    demo=self.demo), 404)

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
            body = ("<h1>Angebote</h1><div class='card empty'><p><b>Noch keine Daten.</b></p>"
                    "<p>Der Abruf läuft täglich um 18:00, die KI-Analyse um 19:00.</p>"
                    "<p><a class='btn primary' href='/tasks'>Suchaufträge ansehen</a></p></div>")
            return html_response(layout("Angebote", body, active="offers", demo=self.demo))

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
                parts.append(f'<h2 class="group">{h(label)} <span class="muted">{note}</span>{more}</h2>'
                             + render(group, show_task=False))
            cards = "".join(parts)
        body = (f"<div class='pagehead'><h1>Angebote</h1>{toggle}</div>"
                f"<nav class='seg' aria-label='Ansicht'>{seg}</nav>{filters}{chips}{cards}")
        resp = html_response(layout("Angebote", body, active="offers", demo=self.demo))
        if view_param in VIEWS:
            resp.headers["Set-Cookie"] = f"view={view_param}; Path=/; Max-Age=31536000; SameSite=Lax"
        return resp

    # ----------------------------------------------------------------- Aufträge

    def page_tasks(self, req: Request) -> Response:
        tasks = load_tasks(self.config)
        total_calls = sum(t.estimated_calls() for t in tasks if t.is_active())
        budget = self.config.api.daily_call_limit
        pct = min(100, round(100 * total_calls / budget)) if budget else 0
        cards = "".join(_task_card(t, self.config) for t in tasks) or '<div class="card empty">Noch keine Suchaufträge.</div>'
        body = f"""
<h1>Suchaufträge</h1>
<p class="muted small">Alle aktiven Aufträge laufen täglich um 18:00 und werden um 19:00 von der KI analysiert –
je Auftrag eine Rangliste mit höchstens {self.config.ranking.max_entries_per_task} Empfehlungen.</p>
<a class="btn primary block" href="/tasks/new">+ Neuer Suchauftrag</a>
<div class="card stat" style="margin:12px 0">
  <div class="small muted">Geschätzte API-Calls pro Lauf</div>
  <div><b>{total_calls}</b> <span class="muted">von {num(budget)} pro Tag</span></div>
  <div class="meter"><i style="width:{max(pct, 1)}%"></i></div>
</div>
<div class="grid">{cards}</div>"""
        return html_response(layout("Suchaufträge", body, active="tasks", flash=FLASH.get(req.q("msg"), ""), demo=self.demo))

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
        body = _task_form(values, errors or {}, original_id=tid, config=self.config)
        title = "Suchauftrag bearbeiten" if tid else "Neuer Suchauftrag"
        return html_response(layout(title, body, active="tasks", demo=self.demo), 400 if errors else 200)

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
        head = (f"<h1>Vorschau: {h(spec.label)}</h1><p class='muted small'>Live-Suche ohne Detailabruf – "
                f"verbraucht ca. {calls} API-Calls. Es wird nichts gespeichert.</p>")
        try:
            client = self._client()
        except ConfigError as exc:
            body = head + f"<div class='notice'>{h(str(exc))}</div><a class='btn' href='/tasks'>Zurück</a>"
            return html_response(layout("Vorschau", body, active="tasks", demo=self.demo))
        try:
            found = run_search(client, spec, country=self.config.country)
        except EbayApiError as exc:
            body = head + f"<div class='error'>Suche fehlgeschlagen: {h(str(exc))}</div><a class='btn' href='/tasks'>Zurück</a>"
            return html_response(layout("Vorschau", body, active="tasks", demo=self.demo))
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
        return html_response(layout("Vorschau", body, active="tasks", demo=self.demo))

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
        try:
            load_credentials(cfg.root)
            creds_ok = True
        except ConfigError:
            creds_ok = False
        tasks = load_tasks(cfg)
        active = [t for t in tasks if t.is_active()]
        expired = [t for t in tasks if t.enabled and t.is_expired()]
        calls = int(usage.get("api_calls", 0))
        pct = min(100, round(100 * calls / cfg.api.daily_call_limit)) if cfg.api.daily_call_limit else 0
        days = list_days(cfg)
        log_tail = _tail(cfg.logs_dir / "ebay_scraper.log", 60)

        run_html = "<p class='muted'>Noch kein Lauf.</p>"
        if run:
            finished = parse_iso(run.get("finished_at"))
            run_html = (f"<dl class='kv'><dt>Zeit</dt><dd>{finished.astimezone():%d.%m.%Y %H:%M} Uhr</dd>" if finished else "<dl class='kv'>")
            run_html += (f"<dt>Kandidaten</dt><dd>{run.get('candidates', '–')}</dd>"
                         f"<dt>API-Calls</dt><dd>{run.get('api_calls', '–')}</dd>"
                         f"<dt>Fehler</dt><dd>{len(run.get('errors') or [])}</dd>"
                         f"<dt>Modus</dt><dd>{'Probelauf (Mock)' if run.get('dry_run') else 'echt'}</dd></dl>")
        exp_txt = f", {len(expired)} abgelaufen" if expired else ""
        body = f"""<h1>Status</h1>
<div class="grid">
 <div class="card stat"><div class="small muted">API-Calls heute</div><div class="v">{num(calls)} <span class="small muted">/ {num(cfg.api.daily_call_limit)}</span></div>
   <div class="meter"><i style="width:{max(pct, 1)}%"></i></div>
   <div class="small muted">Token-Anfragen heute: {usage.get('token_requests', 0)} / {cfg.api.daily_token_limit}</div></div>
 <div class="card stat"><div class="small muted">Einrichtung</div>
   <dl class="kv"><dt>API-Schlüssel</dt><dd>{'<span class="b good">vorhanden</span>' if creds_ok else '<span class="b bad">fehlen (.env)</span>'}</dd>
   <dt>PLZ</dt><dd>{'<span class="b warn">nicht gesetzt</span>' if cfg.zip_is_placeholder else h(cfg.zip_code)}</dd>
   <dt>Umgebung</dt><dd>{h(cfg.api.environment)} · {h(cfg.api.marketplace_id)}</dd>
   <dt>Aufträge</dt><dd>{len(active)} aktiv von {len(tasks)}{exp_txt}</dd>
   <dt>Daten</dt><dd>{len(days)} Tage, neuester: {h(de_date(days[0])) if days else '–'}</dd></dl></div>
 <div class="card stat"><div class="small muted">Letzter Abruf</div>{run_html}</div>
 <div class="card stat"><div class="small muted">Zeitplan (Europe/Berlin)</div>
   <dl class="kv"><dt>18:00</dt><dd>Angebote holen + pushen</dd><dt>19:00</dt><dd>KI-Analyse (Cloud)</dd><dt>20:00</dt><dd>Ergebnisse holen</dd></dl></div>
</div>
<h2>Log (letzte Zeilen)</h2>
<pre class="log">{h(log_tail) or 'Noch keine Log-Einträge.'}</pre>"""
        return html_response(layout("Status", body, active="status", demo=self.demo))


# --------------------------------------------------------------------------- Bausteine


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


def _task_card(t: SearchSpec, config: Config) -> str:
    cats = ", ".join(t.category_label(i) for i in range(len(t.category_ids))) or "alle Kategorien"
    lo, hi = t.price_min_eur, t.price_max_eur
    price = ("beliebig" if lo is None and hi is None else
             f"ab {eur(lo, digits=0)}" if hi is None else
             f"bis {eur(hi, digits=0)}" if lo is None else f"{eur(lo, digits=0)} – {eur(hi, digits=0)}")
    formats = " + ".join(["Sofort-Kaufen"] * ("FIXED_PRICE" in t.buying_options)
                         + [f"Auktionen (< {t.auction_ends_within_hours:g} h)"] * ("AUCTION" in t.buying_options))
    conds = ", ".join(CONDITION_LABELS[c] for c in t.conditions)
    queries = ", ".join(f"„{h(q)}“" for q in t.queries)
    profile = config.prefilter.profile(t.profile).label
    expired = t.is_expired()
    runtime = (f'<span class="b bad">abgelaufen am {h(de_date(t.ends_on))}</span>' if expired
               else f"bis {h(de_date(t.ends_on))}" if t.ends_on else "unbegrenzt")
    notes = f'<p class="small" style="margin:0"><b>Für die KI:</b> {h(t.notes)}</p>' if t.notes else ""
    off = "" if t.is_active() else " off"
    return f"""<article class="card task{off}">
<div class="task-head"><h3>{h(t.label)}</h3>
 <form method="post" action="/tasks/{h(t.id)}/toggle"><button class="switch{' on' if t.enabled else ''}" aria-pressed="{str(t.enabled).lower()}">{'Aktiv' if t.enabled else 'Pausiert'}</button></form></div>
<div class="small muted">{queries} · {h(cats)}</div>
<dl class="kv"><dt>Preis</dt><dd>{price}</dd><dt>Format</dt><dd>{h(formats)}</dd><dt>Zustand</dt><dd>{h(conds)}</dd>
<dt>Filter</dt><dd>{h(profile)}</dd><dt>Laufzeit</dt><dd>{runtime}</dd>
<dt>Umfang</dt><dd>{t.max_results} Treffer, {t.detail_candidates} an die KI (≈ {t.estimated_calls()} Calls)</dd></dl>
{notes}
<div class="actions">
 <a class="btn" href="/tasks/{h(t.id)}/edit">Bearbeiten</a>
 <a class="btn" href="/tasks/{h(t.id)}/preview">Vorschau</a>
 <form method="post" action="/tasks/{h(t.id)}/delete" onsubmit="return confirm('Suchauftrag „{h(t.label)}“ wirklich löschen?')">
  <button class="btn danger">Löschen</button></form>
</div></article>"""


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

    return f"""<h1>{'Suchauftrag bearbeiten' if original_id else 'Neuer Suchauftrag'}</h1>
{general_err}
<form class="stack" method="post" action="/tasks/save" novalidate>
<input type="hidden" name="original_id" value="{h(original_id or '')}">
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
<fieldset><legend>Laufzeit</legend>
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
  <label class="pill"><input type="checkbox" name="enabled" value="1"{checked(bool(v.get('enabled', True)))}>Aktiv</label>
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
