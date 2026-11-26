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
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, quote, urlencode, urlsplit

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


def money(v: float | None) -> str:
    """Wie eur(), aber volle Beträge ab 1.000 € ohne Cent („10.900 €“ statt „10.900,00 €“)."""
    if v is not None and abs(v) >= 1000 and abs(v - round(v)) < 0.005:
        return eur(v, digits=0)
    return eur(v)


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
:root{--bg:#f5f6f8;--surface:#ffffff;--surface-2:#f0f2f5;--surface-3:#e4e7ec;--raised:#ffffff;
--text:#0d1016;--text-2:#4a5160;--text-3:#7d8492;--border:#e6e8ec;--border-2:#d5d9e0;
--accent:#3366ff;--accent-strong:#2550e6;--accent-soft:rgba(51,102,255,.10);--accent-ink:#ffffff;
--good:#08784a;--good-soft:rgba(16,170,106,.12);--warn:#9a5a00;--warn-soft:rgba(245,158,11,.16);
--bad:#cc2a1d;--bad-soft:rgba(240,68,56,.11);--glass:rgba(245,246,248,.8);
--shadow-sm:0 1px 2px rgba(16,24,40,.05);
--shadow:0 1px 2px rgba(16,24,40,.04),0 10px 28px -10px rgba(16,24,40,.16);
--shadow-lg:0 24px 64px -16px rgba(16,24,40,.38);color-scheme:light;
--r-sm:8px;--r:12px;--r-lg:16px;--r-xl:22px;--gutter:16px;--ease:cubic-bezier(.22,.8,.24,1)}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#09090b;--surface:#121316;--surface-2:#1a1b20;--surface-3:#25272e;--raised:#2b2d35;
--text:#f1f2f4;--text-2:#b4b8c2;--text-3:#80869a;--border:#202228;--border-2:#2f323a;
--accent:#7c9bff;--accent-strong:#a3b8ff;--accent-soft:rgba(124,155,255,.15);--accent-ink:#0a0c14;
--good:#3ad99a;--good-soft:rgba(58,217,154,.13);--warn:#f7bd4a;--warn-soft:rgba(247,189,74,.14);
--bad:#ff7366;--bad-soft:rgba(255,115,102,.14);--glass:rgba(9,9,11,.74);
--shadow-sm:0 0 0 1px rgba(255,255,255,.015);
--shadow:0 0 0 1px rgba(255,255,255,.03),0 14px 36px -14px rgba(0,0,0,.7);
--shadow-lg:0 24px 70px -10px rgba(0,0,0,.8);color-scheme:dark;}}
:root[data-theme=dark]{--bg:#09090b;--surface:#121316;--surface-2:#1a1b20;--surface-3:#25272e;--raised:#2b2d35;
--text:#f1f2f4;--text-2:#b4b8c2;--text-3:#80869a;--border:#202228;--border-2:#2f323a;
--accent:#7c9bff;--accent-strong:#a3b8ff;--accent-soft:rgba(124,155,255,.15);--accent-ink:#0a0c14;
--good:#3ad99a;--good-soft:rgba(58,217,154,.13);--warn:#f7bd4a;--warn-soft:rgba(247,189,74,.14);
--bad:#ff7366;--bad-soft:rgba(255,115,102,.14);--glass:rgba(9,9,11,.74);
--shadow-sm:0 0 0 1px rgba(255,255,255,.015);
--shadow:0 0 0 1px rgba(255,255,255,.03),0 14px 36px -14px rgba(0,0,0,.7);
--shadow-lg:0 24px 70px -10px rgba(0,0,0,.8);color-scheme:dark;}
@media (min-width:720px){:root{--gutter:24px}}
*,*::before,*::after{box-sizing:border-box}
html{-webkit-text-size-adjust:100%;text-size-adjust:100%;scroll-padding-top:72px;background:var(--bg)}
body{margin:0;background:var(--bg);color:var(--text);
font:15px/1.5 -apple-system,BlinkMacSystemFont,"SF Pro Text","Segoe UI Variable Text","Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif;
-webkit-font-smoothing:antialiased;-moz-osx-font-smoothing:grayscale;text-rendering:optimizeLegibility}
a{color:var(--accent);text-decoration:none}
button,input,select,textarea{font:inherit;color:inherit}
img{display:block;max-width:100%}
svg{flex:none}
h1,h2,h3{letter-spacing:-.015em}
.amount,.rp,.tv,.iv,.jv b,.kv dd,.v{font-variant-numeric:tabular-nums}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.skip{position:absolute;left:-9999px;top:10px;z-index:100;background:var(--surface);color:var(--text);padding:10px 14px;border-radius:10px;box-shadow:var(--shadow)}
.skip:focus{left:10px}
.small{font-size:13px}.muted{color:var(--text-3)}
@media (prefers-reduced-motion:reduce){*,*::before,*::after{transition:none!important;animation:none!important}}

/* ---------- Kopfzeile ---------- */
header.top{position:sticky;top:0;z-index:20;background:var(--glass);-webkit-backdrop-filter:saturate(180%) blur(20px);
backdrop-filter:saturate(180%) blur(20px);border-bottom:1px solid var(--border);
padding:env(safe-area-inset-top) max(8px,env(safe-area-inset-right)) 0 max(8px,env(safe-area-inset-left))}
.top-inner{max-width:1240px;margin:0 auto;height:56px;display:flex;align-items:center;gap:4px;padding:0 calc(var(--gutter) - 8px)}
.ptitle{flex:1;min-width:0;display:flex;align-items:center;gap:8px;font-size:17px;font-weight:650;letter-spacing:-.015em}
.ptitle>span:first-child{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.demo-pill{flex:none;font-size:10.5px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:var(--warn);
background:var(--warn-soft);padding:3px 8px;border-radius:999px}
.hactions{display:flex;align-items:center;gap:6px}
.iconbtn{display:inline-flex;align-items:center;justify-content:center;width:40px;height:40px;border-radius:11px;border:0;
background:transparent;color:var(--text);cursor:pointer;flex:none;-webkit-tap-highlight-color:transparent;
transition:background .15s var(--ease),transform .1s}
.iconbtn svg{width:21px;height:21px}
.iconbtn:active{transform:scale(.94);background:var(--surface-2)}
@media (hover:hover){.iconbtn:hover{background:var(--surface-2)}}
.iconbtn.primary{background:var(--accent);color:var(--accent-ink);box-shadow:0 6px 16px -6px var(--accent)}
@media (hover:hover){.iconbtn.primary:hover{background:var(--accent-strong)}}
.iconbtn.danger{color:var(--text-3)}
.iconbtn.danger:active{color:var(--bad);background:var(--bad-soft)}
@media (hover:hover){.iconbtn.danger:hover{color:var(--bad);background:var(--bad-soft)}}
.iconbtn.subtle{color:var(--text-3)}
.menu-btn{margin-left:-4px}

/* ---------- Seitenmenü ---------- */
.drawer{position:fixed;top:0;bottom:0;left:0;z-index:40;width:min(86vw,296px);display:flex;flex-direction:column;
background:var(--surface);border-right:1px solid var(--border);overflow-y:auto;
padding:calc(10px + env(safe-area-inset-top)) 12px calc(14px + env(safe-area-inset-bottom)) max(12px,env(safe-area-inset-left));
transform:translateX(-105%);visibility:hidden;transition:transform .3s var(--ease),visibility .3s}
body.menu-open .drawer{transform:none;visibility:visible;box-shadow:var(--shadow-lg)}
.scrim{position:fixed;inset:0;z-index:35;background:rgba(6,8,12,.45);-webkit-backdrop-filter:blur(3px);backdrop-filter:blur(3px);
opacity:0;pointer-events:none;transition:opacity .3s var(--ease)}
body.menu-open .scrim{opacity:1;pointer-events:auto}
body.menu-open{overflow:hidden}
.dhead{display:flex;align-items:center;justify-content:space-between;height:48px;padding:0 0 0 6px;margin-bottom:14px}
.brand{display:flex;align-items:center;gap:10px;color:var(--text);font-weight:700;font-size:17px;letter-spacing:-.02em}
.brand .logo{width:30px;height:30px;border-radius:9px;box-shadow:0 6px 16px -6px rgba(51,102,255,.7)}
.brand b{color:var(--accent);font-weight:700}
.dnav{display:flex;flex-direction:column;gap:2px}
.ditem{display:flex;align-items:center;gap:12px;height:44px;padding:0 12px;border-radius:11px;color:var(--text-2);font-weight:560;
transition:background .15s var(--ease),color .15s}
.ditem svg{width:20px;height:20px;color:var(--text-3);transition:color .15s}
@media (hover:hover){.ditem:hover{background:var(--surface-2);color:var(--text)}}
.ditem.on{background:var(--accent-soft);color:var(--accent)}
.ditem.on svg{color:var(--accent)}
.ditem .n{margin-left:auto;font-size:12px;font-weight:600;color:var(--text-3);background:var(--surface-2);padding:2px 8px;border-radius:999px}
.ditem.on .n{background:transparent;color:var(--accent)}
.sdot{margin-left:auto;width:8px;height:8px;border-radius:50%;background:var(--good);flex:none;box-shadow:0 0 0 3px var(--good-soft)}
.sdot.warn{background:var(--warn);box-shadow:0 0 0 3px var(--warn-soft)}
.sdot.bad{background:var(--bad);box-shadow:0 0 0 3px var(--bad-soft)}
.sdot.info,.sdot.off{background:var(--text-3);box-shadow:none;opacity:.6}
.dfoot{margin-top:auto;display:flex;flex-direction:column;gap:14px;padding:16px 6px 0;border-top:1px solid var(--border)}
.dstat{display:grid;grid-template-columns:auto 1fr;gap:4px 12px;font-size:12.5px;color:var(--text-3)}
.dstat b{color:var(--text-2);font-weight:560;text-align:right}
.theme{display:flex;background:var(--surface-2);border-radius:11px;padding:3px}
.theme a{flex:1;display:flex;align-items:center;justify-content:center;height:32px;border-radius:8px;color:var(--text-3);
transition:background .15s,color .15s}
.theme a svg{width:16px;height:16px}
.theme a.on{background:var(--raised);color:var(--text);box-shadow:var(--shadow-sm)}
.dsrc{font-size:11.5px;color:var(--text-3);opacity:.8}
@media (min-width:1200px){
 body{padding-left:280px}
 .drawer{width:280px;transform:none;visibility:visible;transition:none;box-shadow:none!important}
 body.menu-open{overflow:auto}
 .menu-btn,.dclose,.scrim{display:none}
 .top-inner{padding-left:calc(var(--gutter) + 4px)}
}

/* ---------- Inhalt ---------- */
main{max-width:1240px;margin:0 auto;padding:16px var(--gutter) 48px;min-width:0}
@media (min-width:720px){main{padding-top:24px}}
.card{background:var(--surface);border:1px solid var(--border);border-radius:var(--r-lg);box-shadow:var(--shadow-sm)}
.lead{margin:0 2px 14px;font-size:13.5px;color:var(--text-3)}
.error{display:flex;gap:10px;align-items:flex-start;background:var(--bad-soft);color:var(--bad);padding:12px 14px;border-radius:var(--r);
margin-bottom:14px;font-weight:550;font-size:14px}
.notice{background:var(--warn-soft);color:var(--warn);padding:12px 14px;border-radius:var(--r);margin-bottom:14px;font-weight:550;font-size:14px}
.banner{display:flex;align-items:center;gap:12px;padding:10px 12px;border-radius:var(--r-lg);margin-bottom:16px;color:var(--text);
background:var(--surface);border:1px solid var(--border);box-shadow:var(--shadow-sm);transition:border-color .15s}
@media (hover:hover){.banner:hover{border-color:var(--border-2)}}
.banner .bicon{width:34px;height:34px;border-radius:10px;display:flex;align-items:center;justify-content:center;flex:none}
.banner .bicon svg{width:18px;height:18px}
.banner.warn .bicon{background:var(--warn-soft);color:var(--warn)}
.banner.bad .bicon{background:var(--bad-soft);color:var(--bad)}
.banner .btext{flex:1;min-width:0;display:flex;flex-direction:column}
.banner .btext b{font-size:14px;font-weight:600}
.banner .btext small{font-size:12.5px;color:var(--text-3);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.banner>svg{width:18px;height:18px;color:var(--text-3)}
.toast{position:fixed;left:50%;bottom:calc(22px + env(safe-area-inset-bottom));z-index:60;display:flex;align-items:center;gap:10px;
padding:12px 16px 12px 14px;border-radius:14px;background:var(--text);color:var(--bg);font-weight:560;font-size:14px;
box-shadow:var(--shadow-lg);transform:translateX(-50%);animation:toast 4s var(--ease) forwards;pointer-events:none;white-space:nowrap}
.toast svg{width:18px;height:18px;color:var(--good)}
@keyframes toast{0%{opacity:0;transform:translate(-50%,14px) scale(.98)}8%{opacity:1;transform:translate(-50%,0) scale(1)}
85%{opacity:1;transform:translate(-50%,0)}100%{opacity:0;transform:translate(-50%,6px);visibility:hidden}}

/* ---------- Werkzeugleiste ---------- */
.toolbar{display:flex;flex-direction:column;gap:10px;margin-bottom:12px}
@media (min-width:900px){.toolbar{flex-direction:row;align-items:center}.toolbar .segmented{flex:1;max-width:520px}.toolbar .filters{flex:1}}
.segmented{display:flex;gap:2px;padding:3px;background:var(--surface-2);border-radius:12px}
.segmented a{flex:1;display:flex;align-items:center;justify-content:center;gap:6px;height:36px;padding:0 8px;border-radius:9px;
color:var(--text-2);font-weight:600;font-size:14px;white-space:nowrap;transition:background .2s var(--ease),color .2s}
.segmented a.on{background:var(--raised);color:var(--text);box-shadow:var(--shadow-sm),0 1px 3px rgba(16,24,40,.08)}
.segmented .cnt{font-size:12px;font-weight:600;color:var(--text-3)}
.segmented a.on .cnt{color:var(--accent)}
.filters{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:8px}
.select{position:relative;display:flex;align-items:center;min-width:0}
.select select{-webkit-appearance:none;appearance:none;width:100%;height:42px;padding:0 34px 0 38px;border-radius:12px;
border:1px solid var(--border);background:var(--surface);color:var(--text);font-size:16px;font-weight:550;cursor:pointer;
box-shadow:var(--shadow-sm);text-overflow:ellipsis}
.select select:focus{outline:none;border-color:var(--accent);box-shadow:0 0 0 4px var(--accent-soft)}
.select>svg{position:absolute;pointer-events:none;color:var(--text-3)}
.select>svg:first-child{left:12px;width:17px;height:17px}
.select>svg:last-child{right:11px;width:16px;height:16px}
.select.plain select{padding-left:14px;background:var(--surface-2);border-color:transparent;box-shadow:none;height:46px}
.viewtoggle{display:flex;padding:3px;background:var(--surface-2);border-radius:11px}
.viewtoggle a{display:flex;align-items:center;justify-content:center;width:34px;height:30px;border-radius:8px;color:var(--text-3);
transition:background .2s var(--ease),color .2s}
.viewtoggle a.on{background:var(--raised);color:var(--text);box-shadow:var(--shadow-sm),0 1px 3px rgba(16,24,40,.08)}
.viewtoggle svg{width:17px;height:17px}
.chips{display:flex;gap:6px;overflow-x:auto;scrollbar-width:none;margin:0 calc(-1 * var(--gutter)) 14px;padding:2px var(--gutter);
-webkit-mask-image:linear-gradient(90deg,transparent 0,#000 var(--gutter),#000 calc(100% - 32px),transparent);
mask-image:linear-gradient(90deg,transparent 0,#000 var(--gutter),#000 calc(100% - 32px),transparent)}
.chips::-webkit-scrollbar{display:none}
.chips a{flex:none;display:flex;align-items:center;gap:7px;height:34px;padding:0 14px;border-radius:999px;border:1px solid var(--border);
background:var(--surface);color:var(--text-2);font-size:13.5px;font-weight:560;white-space:nowrap;transition:all .15s var(--ease)}
.chips a .n{font-size:12px;color:var(--text-3);font-weight:600}
.chips a.on{background:var(--text);border-color:var(--text);color:var(--bg)}
.chips a.on .n{color:inherit;opacity:.65}
@media (hover:hover){.chips a:not(.on):hover{border-color:var(--border-2);color:var(--text)}}

/* ---------- Kennzahlen ---------- */
.insights{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin:0 0 22px}
@media (min-width:720px){.insights{grid-template-columns:none;grid-auto-flow:column;grid-auto-columns:minmax(0,1fr)}}
.insights::-webkit-scrollbar{display:none}
.insight{background:var(--surface);border:1px solid var(--border);border-radius:var(--r-lg);padding:12px 14px;box-shadow:var(--shadow-sm);min-width:0}
.insight .il{display:flex;align-items:center;gap:6px;font-size:12px;color:var(--text-3);font-weight:560;white-space:nowrap}
.insight .il svg{width:14px;height:14px}
.insight .iv{font-size:21px;font-weight:700;letter-spacing:-.025em;margin-top:4px;line-height:1.2;white-space:nowrap}
.insight .iv.good{color:var(--good)}.insight .iv.warn{color:var(--warn)}
.insight .is{font-size:12px;color:var(--text-3);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px}

/* ---------- Gruppen ---------- */
.group+.group{margin-top:30px}
.ghead{display:flex;align-items:flex-end;justify-content:space-between;gap:12px;margin:0 2px 12px}
.ghead h2{margin:0;font-size:18px;font-weight:700}
.ghead p{margin:3px 0 0;font-size:13px;color:var(--text-3)}
.glink{display:inline-flex;align-items:center;gap:2px;font-size:13.5px;font-weight:600;white-space:nowrap;padding:6px 0}
.glink svg{width:16px;height:16px}

/* ---------- Angebotskarten ---------- */
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,300px),1fr));gap:16px}
.offer{display:flex;flex-direction:column;min-width:0;background:var(--surface);border:1px solid var(--border);border-radius:var(--r-xl);
overflow:hidden;box-shadow:var(--shadow-sm);transition:transform .25s var(--ease),box-shadow .25s var(--ease),border-color .25s}
@media (hover:hover){.offer:hover{transform:translateY(-3px);box-shadow:var(--shadow);border-color:var(--border-2)}}
.media{position:relative;display:block;aspect-ratio:16/10;background:var(--surface-2);overflow:hidden;isolation:isolate}
.media .bg{position:absolute;inset:0;width:100%;height:100%;object-fit:cover;filter:blur(26px) saturate(1.35);transform:scale(1.3);opacity:.55}
.media .fg{position:relative;width:100%;height:100%;object-fit:contain;transition:transform .5s var(--ease)}
@media (hover:hover){.offer:hover .media .fg{transform:scale(1.035)}}
.media .ph{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;color:var(--text-3)}
.media .ph svg{width:30px;height:30px;opacity:.55}
.media.noimg img{display:none}
.ovl{position:absolute;top:10px;z-index:2;display:flex;gap:6px;flex-wrap:wrap}
.ovl.tl{left:10px}.ovl.tr{right:10px;justify-content:flex-end}
.tag{display:inline-flex;align-items:center;gap:6px;height:26px;padding:0 10px;border-radius:999px;font-size:12px;font-weight:650;
background:rgba(14,16,22,.6);color:#fff;-webkit-backdrop-filter:blur(12px) saturate(170%);backdrop-filter:blur(12px) saturate(170%);
white-space:nowrap;box-shadow:0 2px 8px -2px rgba(0,0,0,.25)}
.tag svg{width:13px;height:13px}
.tag i{width:7px;height:7px;border-radius:50%;background:#fff}
.tag i.good{background:#3ad99a}.tag i.warn{background:#f7bd4a}.tag i.bad{background:#ff7366}
.tag.rank{background:var(--accent);color:var(--accent-ink);padding:0 9px}
.tag.warn{background:rgba(247,180,40,.94);color:#231700}
.tag.bad{background:rgba(232,60,48,.94);color:#fff}
.obody{display:flex;flex-direction:column;gap:11px;padding:14px 16px 16px;flex:1}
.otitle{margin:0;font-size:15.5px;font-weight:620;line-height:1.35;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;
overflow:hidden;overflow-wrap:anywhere}
.otitle a{color:var(--text)}
.headline{display:flex;gap:7px;align-items:flex-start;margin:-5px 0 0;font-size:13.5px;color:var(--text-2);line-height:1.4}
.headline svg{width:14px;height:14px;color:var(--accent);margin-top:2px}
.oprice{display:flex;align-items:baseline;flex-wrap:wrap;gap:4px 10px}
.amount{font-size:23px;font-weight:720;letter-spacing:-.03em;line-height:1.15}
.was{font-size:13px;color:var(--text-3)}
.unit{font-size:13px;color:var(--text-3);font-weight:560}
.delta{display:inline-flex;align-items:center;gap:4px;height:22px;padding:0 8px;border-radius:999px;font-size:12px;font-weight:650;
background:var(--surface-2);color:var(--text-2);align-self:center}
.delta svg{width:13px;height:13px}
.delta.good{background:var(--good-soft);color:var(--good)}
.attrs{display:flex;flex-wrap:wrap;gap:6px}
.attr{display:inline-flex;align-items:center;gap:6px;min-height:26px;padding:3px 10px;border-radius:9px;background:var(--surface-2);
font-size:12.5px;color:var(--text);max-width:100%;line-height:1.3}
.attr::before{content:"";width:6px;height:6px;border-radius:50%;background:var(--text-3);opacity:.45;flex:none}
.attr.good{background:var(--good-soft)}.attr.good::before{background:var(--good);opacity:1}
.attr.warn{background:var(--warn-soft)}.attr.warn::before{background:var(--warn);opacity:1}
.attr.bad{background:var(--bad-soft)}.attr.bad::before{background:var(--bad);opacity:1}
.attr .k{color:var(--text-2)}
.attr b{font-weight:650;overflow-wrap:anywhere}
.reasonbox{display:flex;gap:10px;align-items:flex-start;padding:10px 12px;border-radius:11px;background:var(--bad-soft);font-size:13.5px;line-height:1.45}
.reasonbox svg{width:16px;height:16px;color:var(--bad);margin-top:1px}
details.more summary{list-style:none;display:inline-flex;align-items:center;gap:7px;height:30px;cursor:pointer;font-size:13.5px;
font-weight:600;color:var(--text-2);user-select:none}
details.more summary::-webkit-details-marker{display:none}
details.more summary>svg:first-child{width:15px;height:15px;color:var(--accent)}
details.more summary .sc{font-weight:560;color:var(--text-3)}
details.more summary .chev{width:15px;height:15px;color:var(--text-3);transition:transform .2s var(--ease)}
details.more[open] summary .chev{transform:rotate(180deg)}
.mbody{margin-top:8px;padding:12px 14px;border-radius:12px;background:var(--surface-2);font-size:14px;color:var(--text-2);
display:flex;flex-direction:column;gap:10px;line-height:1.5}
.mbody p{margin:0}
.risks{margin:0;padding:0;list-style:none;display:flex;flex-direction:column;gap:5px}
.risks li{display:flex;gap:8px;align-items:flex-start;font-size:13px}
.risks svg{width:15px;height:15px;color:var(--warn);margin-top:2px}
.ofoot{display:flex;align-items:center;gap:10px;margin-top:auto;padding-top:12px;border-top:1px solid var(--border)}
.facts{flex:1;min-width:0;display:flex;flex-wrap:wrap;gap:4px 12px;font-size:12.5px;color:var(--text-3)}
.fact{display:inline-flex;align-items:center;gap:5px;white-space:nowrap;max-width:100%;overflow:hidden;text-overflow:ellipsis}
.fact svg{width:14px;height:14px}
.fact.good{color:var(--good)}.fact.warn{color:var(--warn)}.fact.bad{color:var(--bad)}
.ext{display:inline-flex;align-items:center;gap:6px;height:34px;padding:0 13px;border-radius:10px;background:var(--surface-2);color:var(--text);
font-size:13.5px;font-weight:620;white-space:nowrap;flex:none;transition:background .15s,color .15s}
.ext svg{width:14px;height:14px}
@media (hover:hover){.ext:hover{background:var(--accent);color:var(--accent-ink)}}

/* ---------- kompakte Liste ---------- */
.list{background:var(--surface);border:1px solid var(--border);border-radius:var(--r-lg);overflow:hidden;box-shadow:var(--shadow-sm)}
.row{position:relative;display:grid;grid-template-columns:52px minmax(0,1fr) auto;grid-template-rows:auto auto;column-gap:12px;row-gap:3px;
align-items:center;padding:11px 14px 11px 12px;color:var(--text);-webkit-tap-highlight-color:transparent;transition:background .15s}
.row+.row::before{content:"";position:absolute;top:0;left:76px;right:0;height:1px;background:var(--border)}
.row:active{background:var(--surface-2)}
@media (hover:hover){.row:hover{background:var(--surface-2)}}
.rimg{position:relative;grid-row:1/3;width:52px;height:52px;border-radius:11px;overflow:hidden;background:var(--surface-2);
display:flex;align-items:center;justify-content:center;color:var(--text-3)}
.rimg svg{width:20px;height:20px;opacity:.55}
.rimg img{position:absolute;inset:0;width:100%;height:100%;object-fit:cover}
.rt{font-size:15px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;min-width:0}
.rp{font-size:15px;font-weight:700;text-align:right;white-space:nowrap;letter-spacing:-.015em}
.rm{display:flex;align-items:center;gap:10px;min-width:0;overflow:hidden;white-space:nowrap;font-size:12.5px;color:var(--text-3);
-webkit-mask-image:linear-gradient(90deg,#000 88%,transparent);mask-image:linear-gradient(90deg,#000 88%,transparent)}
.rm b{font-weight:600;color:var(--text-2)}
.rs{font-size:12px;color:var(--text-3);text-align:right;white-space:nowrap}
.rtask{font-weight:600;color:var(--text-2);flex:none}
.rank{display:inline-flex;align-items:center;justify-content:center;min-width:21px;height:21px;padding:0 6px;border-radius:7px;
background:var(--accent-soft);color:var(--accent);font-weight:700;font-size:11.5px;flex:none}
.rank.kaufen{background:var(--good-soft);color:var(--good)}
.rank.beobachten{background:var(--warn-soft);color:var(--warn)}
.dot{display:inline-flex;align-items:center;gap:5px;flex:none}
.dot::before{content:"";width:6px;height:6px;border-radius:50%;background:var(--text-3);opacity:.45;flex:none}
.dot.good::before{background:var(--good);opacity:1}.dot.warn::before{background:var(--warn);opacity:1}
.dot.bad::before{background:var(--bad);opacity:1}
.v-kaufen{color:var(--good);font-weight:650;flex:none}.v-beobachten{color:var(--warn);font-weight:650;flex:none}
.t-good{color:var(--good);font-weight:600;flex:none}.t-warn{color:var(--warn);font-weight:600;flex:none}
.t-bad{color:var(--bad);font-weight:600;flex:none}.t-muted{flex:none}.t-acc{color:var(--accent);font-weight:600;flex:none}
.reason{overflow:hidden;text-overflow:ellipsis}
@media (max-width:599px){
 .rm{flex-wrap:wrap;white-space:normal;column-gap:10px;row-gap:1px;max-height:3.1em;line-height:1.5;-webkit-mask-image:none;mask-image:none}
 .rm .v-kaufen,.rm .v-beobachten{display:none}
 .reason{white-space:nowrap;max-width:100%}
}

/* ---------- Suchaufträge ---------- */
.jrow{position:relative;display:flex;align-items:center;gap:2px;padding:4px 8px 4px 0;transition:background .15s}
.jrow+.jrow::before{content:"";position:absolute;top:0;left:40px;right:0;height:1px;background:var(--border)}
@media (hover:hover){.jrow:hover{background:var(--surface-2)}}
.jmain{flex:1;min-width:0;display:grid;grid-template-columns:8px minmax(0,1fr);column-gap:16px;row-gap:3px;align-items:center;
padding:12px 6px 12px 16px;color:var(--text)}
.jmain .sdot{margin:0}
.jt{font-size:15.5px;font-weight:620;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.jm,.jstat{grid-column:2}
.jm{font-size:13px;color:var(--text-3);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.jstat{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-top:5px;font-size:12.5px;color:var(--text-3)}
.jv b{color:var(--text);font-weight:650}
.spark{color:var(--text-3);opacity:.85;flex:none;display:block}
.spark-now{fill:var(--accent)}
.markettile{display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:2px 16px;padding:16px;margin-bottom:22px}
.markettile .lbl{grid-column:1;grid-row:1;font-size:12.5px;font-weight:560;color:var(--text-3)}
.markettile .v{grid-column:1;grid-row:2;font-size:24px;font-weight:720;letter-spacing:-.03em}
.markettile .v small{font-size:13px;font-weight:560;color:var(--text-3);letter-spacing:0}
.markettile .spark{grid-column:2;grid-row:1/3;width:150px;height:48px}
.markettile .d{grid-column:1/-1;grid-row:3;margin-top:6px;font-size:12.5px;color:var(--text-3)}

/* ---------- Formular ---------- */
.formwrap{max-width:760px;margin:0 auto}
.form{display:flex;flex-direction:column;gap:22px}
details.fcard.adv{display:block;padding:0}
.fsec>h3{margin:0 6px 8px;font-size:12px;font-weight:650;letter-spacing:.06em;text-transform:uppercase;color:var(--text-3)}
.fcard{background:var(--surface);border:1px solid var(--border);border-radius:var(--r-lg);padding:16px;display:flex;flex-direction:column;
gap:18px;box-shadow:var(--shadow-sm)}
.field{display:flex;flex-direction:column;gap:7px;min-width:0}
.flabel{font-size:13.5px;font-weight:600;color:var(--text);display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 8px}
.fhint{font-size:12.5px;color:var(--text-3);line-height:1.45}
.ferr{color:var(--bad);font-size:12.5px;font-weight:600}
.field input:not([type=checkbox]),.field textarea,.sinput input{width:100%;min-height:46px;padding:11px 14px;border-radius:12px;
border:1px solid transparent;background:var(--surface-2);font-size:16px;color:var(--text);
transition:border-color .15s,background .15s,box-shadow .15s}
.field textarea{min-height:96px;resize:vertical;line-height:1.45}
.field input:focus,.field textarea:focus,.sinput input:focus,.select.plain select:focus{outline:none;background:var(--surface);
border-color:var(--accent);box-shadow:0 0 0 4px var(--accent-soft)}
.field input::placeholder,.field textarea::placeholder,.sinput input::placeholder{color:var(--text-3)}
.field input[type=date]{min-height:46px}
.affix{position:relative;display:flex;align-items:center}
.affix input{padding-right:52px!important}
.affix em{position:absolute;right:14px;font-style:normal;font-size:14px;color:var(--text-3);pointer-events:none}
.row2{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:12px}
.choices{display:flex;flex-wrap:wrap;gap:8px}
.choice{position:relative;display:inline-flex}
.choice input{position:absolute;opacity:0;width:1px;height:1px}
.choice span{display:inline-flex;align-items:center;gap:7px;height:40px;padding:0 15px;border-radius:999px;border:1px solid var(--border-2);
background:var(--surface);font-size:14.5px;font-weight:560;color:var(--text-2);cursor:pointer;transition:all .15s var(--ease)}
.choice span svg{width:16px;height:16px;display:none}
.choice input:checked+span{background:var(--accent-soft);border-color:transparent;color:var(--accent);padding-left:12px}
.choice input:checked+span svg{display:block}
.choice input:focus-visible+span{outline:2px solid var(--accent);outline-offset:2px}
.switchrow{display:flex;align-items:center;justify-content:space-between;gap:16px;cursor:pointer}
.switchrow b{display:block;font-size:15px;font-weight:620}
.switchrow small{display:block;font-size:12.5px;color:var(--text-3);margin-top:1px}
input.switch{-webkit-appearance:none;appearance:none;width:51px;height:31px;border-radius:999px;background:var(--surface-3);position:relative;
cursor:pointer;flex:none;margin:0;transition:background .25s var(--ease)}
input.switch::after{content:"";position:absolute;top:2px;left:2px;width:27px;height:27px;border-radius:50%;background:#fff;
box-shadow:0 2px 5px rgba(0,0,0,.22);transition:transform .25s var(--ease)}
input.switch:checked{background:var(--good)}
input.switch:checked::after{transform:translateX(20px)}
.catpick{display:flex;flex-direction:column;gap:10px}
.cat-chosen{display:flex;flex-wrap:wrap;gap:6px}
.cat-chosen:empty::before{content:"Alle Kategorien";display:inline-flex;align-items:center;height:32px;padding:0 12px;border-radius:999px;
background:var(--surface-2);color:var(--text-3);font-size:13.5px;font-weight:560}
.chip-sel{display:inline-flex;align-items:center;gap:2px;height:34px;padding:0 4px 0 13px;border-radius:999px;background:var(--accent-soft);
color:var(--accent);font-size:14px;font-weight:600}
.chip-sel button{border:0;background:transparent;color:inherit;font-size:18px;line-height:1;width:28px;height:28px;border-radius:999px;cursor:pointer}
@media (hover:hover){.chip-sel button:hover{background:var(--accent-soft)}}
.searchrow{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:8px}
.sinput{position:relative;display:flex;align-items:center}
.sinput svg{position:absolute;left:13px;width:17px;height:17px;color:var(--text-3);pointer-events:none}
.sinput input{padding-left:38px!important}
.catres{display:flex;flex-direction:column;gap:6px}
.catres:empty{display:none}
.catopt{display:flex;flex-direction:column;align-items:flex-start;text-align:left;gap:2px;padding:10px 14px;min-height:48px;
border:1px solid var(--border);border-radius:12px;background:var(--surface);color:var(--text);cursor:pointer;transition:border-color .15s,background .15s}
@media (hover:hover){.catopt:hover{border-color:var(--accent);background:var(--accent-soft)}}
details.adv{padding:0}
details.adv>summary{list-style:none;display:flex;align-items:center;justify-content:space-between;padding:16px;cursor:pointer;font-weight:620}
details.adv>summary::-webkit-details-marker{display:none}
details.adv>summary svg{width:18px;height:18px;color:var(--text-3);transition:transform .2s var(--ease)}
details.adv[open]>summary svg{transform:rotate(180deg)}
.advbody{display:flex;flex-direction:column;gap:18px;padding:2px 16px 16px}
.formbar{position:sticky;bottom:0;z-index:5;display:flex;gap:10px;padding:14px 0 calc(14px + env(safe-area-inset-bottom));
background:linear-gradient(to top,var(--bg) 65%,transparent)}
.formbar .btn{flex:1}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:8px;height:46px;padding:0 18px;border-radius:12px;
border:1px solid var(--border-2);background:var(--surface);color:var(--text);font-weight:620;font-size:15px;cursor:pointer;
-webkit-tap-highlight-color:transparent;transition:background .15s,border-color .15s,transform .1s}
.btn:active{transform:scale(.98)}
@media (hover:hover){.btn:hover{border-color:var(--text-3)}}
.btn.primary{background:var(--accent);border-color:var(--accent);color:var(--accent-ink);box-shadow:0 8px 20px -10px var(--accent)}
@media (hover:hover){.btn.primary:hover{background:var(--accent-strong);border-color:var(--accent-strong)}}
.btn.block{width:100%}
.btn svg{width:18px;height:18px}

/* ---------- Status ---------- */
.checks{margin-bottom:16px}
.check{display:flex;gap:12px;align-items:flex-start;padding:13px 16px}
.check+.check{border-top:1px solid var(--border)}
.check>svg{width:20px;height:20px;margin-top:1px}
.check.ok>svg{color:var(--good)}.check.warn>svg{color:var(--warn)}.check.bad>svg{color:var(--bad)}.check.info>svg{color:var(--text-3)}
.check b{display:block;font-size:14.5px;font-weight:620}
.check .d{display:block;font-size:12.5px;color:var(--text-3);margin-top:1px}
.tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,260px),1fr));gap:14px}
.tile{padding:16px;display:flex;flex-direction:column;gap:6px}
.tile .tl{font-size:12.5px;font-weight:560;color:var(--text-3)}
.tile .tv{font-size:26px;font-weight:720;letter-spacing:-.03em;line-height:1.15}
.tile .tv small{font-size:14px;font-weight:560;color:var(--text-3);letter-spacing:0}
.tile .ts{font-size:12.5px;color:var(--text-3)}
.meter{height:6px;border-radius:99px;background:var(--surface-3);overflow:hidden;margin:4px 0}
.meter>i{display:block;height:100%;border-radius:99px;background:var(--accent)}
.state{display:inline-flex;align-items:center;gap:6px;height:22px;padding:0 9px;border-radius:999px;font-size:12px;font-weight:650;
background:var(--surface-2);color:var(--text-2)}
.state.ok{background:var(--good-soft);color:var(--good)}.state.bad{background:var(--bad-soft);color:var(--bad)}
dl.kv{display:grid;grid-template-columns:auto minmax(0,1fr);gap:7px 16px;margin:4px 0 0;font-size:13.5px}
dl.kv dt{color:var(--text-3)}
dl.kv dd{margin:0;overflow-wrap:anywhere;color:var(--text)}
dl.kv dd.good{color:var(--good)}dl.kv dd.warn{color:var(--warn)}dl.kv dd.bad{color:var(--bad)}
.logbox{margin-top:16px}
.logbox>summary{list-style:none;display:flex;align-items:center;justify-content:space-between;padding:14px 16px;cursor:pointer;font-weight:620;font-size:14.5px}
.logbox>summary::-webkit-details-marker{display:none}
.logbox>summary svg{width:18px;height:18px;color:var(--text-3);transition:transform .2s var(--ease)}
.logbox[open]>summary svg{transform:rotate(180deg)}
pre.log{margin:0;padding:14px 16px;border-top:1px solid var(--border);font:12px/1.6 ui-monospace,"SF Mono","Cascadia Mono",Menlo,Consolas,monospace;
color:var(--text-2);overflow:auto;max-height:60vh;white-space:pre}

/* ---------- Vorschau ---------- */
.rej{margin-bottom:8px}
.rej>summary{list-style:none;display:flex;align-items:center;gap:10px;padding:13px 16px;cursor:pointer}
.rej>summary::-webkit-details-marker{display:none}
.rej>summary b{flex:1;font-weight:600;font-size:14.5px}
.rej>summary .n{font-size:12.5px;font-weight:600;color:var(--text-3);background:var(--surface-2);padding:2px 9px;border-radius:999px}
.rej>summary svg{width:16px;height:16px;color:var(--text-3);transition:transform .2s var(--ease)}
.rej[open]>summary svg{transform:rotate(180deg)}
.rej ul{margin:0;padding:4px 16px 14px 34px;display:flex;flex-direction:column;gap:6px;font-size:13.5px}
.rej li span{color:var(--text-3)}
.section-h{margin:28px 2px 12px;font-size:18px;font-weight:700}

/* ---------- Leere Zustände ---------- */
.empty{display:flex;flex-direction:column;align-items:center;text-align:center;gap:6px;padding:44px 22px;background:var(--surface);
border:1px dashed var(--border-2);border-radius:var(--r-xl);color:var(--text-2)}
.empty .eicon{width:52px;height:52px;border-radius:16px;background:var(--accent-soft);color:var(--accent);display:flex;align-items:center;
justify-content:center;margin-bottom:8px}
.empty .eicon svg{width:24px;height:24px}
.empty h3{margin:0;font-size:16.5px;font-weight:650;color:var(--text)}
.empty p{margin:0;font-size:14px;max-width:40ch;color:var(--text-3)}
.empty .btn{margin-top:14px}
"""

FAVICON = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><defs><linearGradient id='g' x1='0' y1='0' x2='1' y2='1'>"
           "<stop offset='0' stop-color='#6b93ff'/><stop offset='1' stop-color='#2f56f0'/></linearGradient></defs>"
           "<rect width='32' height='32' rx='9' fill='url(#g)'/>"
           "<circle cx='16' cy='16' r='9.5' fill='none' stroke='#fff' stroke-opacity='.35' stroke-width='1.8'/>"
           "<circle cx='16' cy='16' r='5' fill='none' stroke='#fff' stroke-opacity='.6' stroke-width='1.8'/>"
           "<path d='M16 16 23 9' stroke='#fff' stroke-width='2.2' stroke-linecap='round'/>"
           "<circle cx='16' cy='16' r='2.2' fill='#fff'/></svg>")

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


def _svg(path: str, cls: str = "") -> str:
    c = f' class="{cls}"' if cls else ""
    return (f'<svg{c} viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" '
            f'stroke-linejoin="round" aria-hidden="true">{path}</svg>')


# Lucide-artige Linien-Icons (24px Raster, 2px Strich)
ICON_MENU = _svg('<path d="M4 6h16M4 12h16M4 18h16"/>')
ICON_CLOSE = _svg('<path d="M18 6 6 18M6 6l12 12"/>')
ICON_TAG = _svg('<path d="M12.6 2.6A2 2 0 0 0 11.2 2H4a2 2 0 0 0-2 2v7.2a2 2 0 0 0 .6 1.4l8.7 8.7a2.4 2.4 0 0 0 3.4 0'
                'l6.6-6.6a2.4 2.4 0 0 0 0-3.4z"/><circle cx="7.5" cy="7.5" r="1" fill="currentColor"/>')
ICON_SEARCH = _svg('<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>')
ICON_PULSE = _svg('<path d="M22 12h-4l-3 9L9 3l-3 9H2"/>')
ICON_PLUS = _svg('<path d="M5 12h14M12 5v14"/>')
ICON_EDIT = _svg('<path d="M21.2 6.8a2.8 2.8 0 0 0-4-4L3.8 16.2a2 2 0 0 0-.5.8l-1.3 4.4a.5.5 0 0 0 .6.6l4.4-1.3'
                 'a2 2 0 0 0 .8-.5z"/><path d="m15 5 4 4"/>')
ICON_TRASH = _svg('<path d="M3 6h18M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2'
                  'M10 11v6M14 11v6"/>')
ICON_EYE = _svg('<path d="M2.1 12.3a1 1 0 0 1 0-.6 10.8 10.8 0 0 1 19.8 0 1 1 0 0 1 0 .6 10.8 10.8 0 0 1-19.8 0"/>'
                '<circle cx="12" cy="12" r="3"/>')
ICON_CARDS = _svg('<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/>'
                  '<rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/>')
ICON_LIST = _svg('<path d="M8 6h13M8 12h13M8 18h13M3 6h.01M3 12h.01M3 18h.01"/>')
ICON_CHEV_DOWN = _svg('<path d="m6 9 6 6 6-6"/>', "chev")
ICON_CHEV_RIGHT = _svg('<path d="m9 18 6-6-6-6"/>')
ICON_EXT = _svg('<path d="M15 3h6v6M10 14 21 3M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/>')
ICON_CLOCK = _svg('<circle cx="12" cy="12" r="10"/><path d="M12 6v6l4 2"/>')
ICON_ALERT = _svg('<path d="m21.7 18-8-14a2 2 0 0 0-3.5 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.7-3"/><path d="M12 9v4M12 17h.01"/>')
ICON_OK = _svg('<circle cx="12" cy="12" r="10"/><path d="m9 12 2 2 4-4"/>')
ICON_FAIL = _svg('<circle cx="12" cy="12" r="10"/><path d="m15 9-6 6M9 9l6 6"/>')
ICON_INFO = _svg('<circle cx="12" cy="12" r="10"/><path d="M12 16v-4M12 8h.01"/>')
ICON_SUN = _svg('<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2'
                'M6.3 17.7l-1.4 1.4M19.1 4.9l-1.4 1.4"/>')
ICON_MOON = _svg('<path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9"/>')
ICON_MONITOR = _svg('<rect width="20" height="14" x="2" y="3" rx="2"/><path d="M8 21h8M12 17v4"/>')
ICON_STORE = _svg('<path d="M3 9l1.5-5h15L21 9"/><path d="M4 9v11h16V9M3 9h18M10 20v-6h4v6"/>')
ICON_USER = _svg('<circle cx="12" cy="8" r="4"/><path d="M4 21a8 8 0 0 1 16 0"/>')
ICON_RETURN = _svg('<path d="M9 14 4 9l5-5"/><path d="M4 9h10.5a5.5 5.5 0 0 1 0 11H11"/>')
ICON_TRUCK = _svg('<path d="M14 18V6a2 2 0 0 0-2-2H4a2 2 0 0 0-2 2v11a1 1 0 0 0 1 1h2M15 18H9M19 18h2a1 1 0 0 0 1-1v-3.6'
                  'a1 1 0 0 0-.2-.6l-3.5-4.4a1 1 0 0 0-.8-.4H14"/><circle cx="17" cy="18" r="2"/><circle cx="7" cy="18" r="2"/>')
ICON_TICKET = _svg('<path d="M2 9a3 3 0 0 1 0 6v2a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-2a3 3 0 0 1 0-6V7a2 2 0 0 0-2-2H4'
                   'a2 2 0 0 0-2 2Z"/><path d="M13 5v2M13 17v2M13 11v2"/>')
ICON_IMAGE = _svg('<rect width="18" height="18" x="3" y="3" rx="2"/><circle cx="9" cy="9" r="2"/>'
                  '<path d="m21 15-3.1-3.1a2 2 0 0 0-2.8 0L6 21"/>')
ICON_DOWN = _svg('<path d="m22 17-8.5-8.5-5 5L2 7"/><path d="M16 17h6v-6"/>')
ICON_UP = _svg('<path d="m22 7-8.5 8.5-5-5L2 17"/><path d="M16 7h6v6"/>')
ICON_SPARK = _svg('<path d="M9.9 15.5A2 2 0 0 0 8.5 14l-6.1-1.6a.5.5 0 0 1 0-1L8.5 9.9A2 2 0 0 0 10 8.5l1.6-6.1a.5.5 0 0 1 1 0'
                  'L14 8.5a2 2 0 0 0 1.4 1.4l6.1 1.6a.5.5 0 0 1 0 1L15.5 14a2 2 0 0 0-1.4 1.4l-1.6 6.1a.5.5 0 0 1-1 0z"/>')
ICON_BOX = _svg('<path d="M21 16V8a2 2 0 0 0-1-1.7l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.7l7 4a2 2 0 0 0 2 0'
                'l7-4A2 2 0 0 0 21 16z"/><path d="M3.3 7 12 12l8.7-5M12 22V12"/>')
ICON_CAMERA = _svg('<path d="M14.5 4h-5L7 7H4a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2h-3z"/>'
                   '<circle cx="12" cy="13" r="3"/>')
ICON_CHECK = _svg('<path d="M20 6 9 17l-5-5"/>')
ICON_CAL = _svg('<rect width="18" height="18" x="3" y="4" rx="2"/><path d="M16 2v4M8 2v4M3 10h18"/>')
ICON_SORT = _svg('<path d="m3 16 4 4 4-4M7 20V4M21 8l-4-4-4 4M17 4v16"/>')

LOGO = ('<svg class="logo" viewBox="0 0 32 32" aria-hidden="true"><defs><linearGradient id="logo-g" x1="0" y1="0" x2="1" y2="1">'
        '<stop offset="0" stop-color="#6b93ff"/><stop offset="1" stop-color="#2f56f0"/></linearGradient></defs>'
        '<rect width="32" height="32" rx="9" fill="url(#logo-g)"/>'
        '<circle cx="16" cy="16" r="9.5" fill="none" stroke="#fff" stroke-opacity=".35" stroke-width="1.8"/>'
        '<circle cx="16" cy="16" r="5" fill="none" stroke="#fff" stroke-opacity=".6" stroke-width="1.8"/>'
        '<path d="M16 16 23 9" stroke="#fff" stroke-width="2.2" stroke-linecap="round"/>'
        '<circle cx="16" cy="16" r="2.2" fill="#fff"/></svg>')

THEMES = ("system", "light", "dark")
THEME_BG = {"light": "#f5f6f8", "dark": "#09090b"}


@dataclass
class NavInfo:
    offers: str = ""
    tasks: str = ""
    status_level: str = "ok"
    foot: list[tuple[str, str]] = field(default_factory=list)
    theme: str = "system"
    path: str = "/"


def layout(title: str, body: str, *, active: str = "", flash: str = "", demo: bool = False, actions: str = "",
           nav: NavInfo | None = None, banner: str = "") -> str:
    nav = nav or NavInfo()
    level_txt = {"ok": "alles in Ordnung", "warn": "Hinweise", "bad": "Fehler"}.get(nav.status_level, "Info")
    items = (("offers", "/", ICON_TAG, "Angebote", f'<span class="n">{h(nav.offers)}</span>' if nav.offers else ""),
             ("tasks", "/tasks", ICON_SEARCH, "Suchen", f'<span class="n">{h(nav.tasks)}</span>' if nav.tasks else ""),
             ("status", "/status", ICON_PULSE, "Status",
              f'<span class="sdot {h(nav.status_level)}" title="{h(level_txt)}" aria-label="Zustand: {h(level_txt)}"></span>'))
    links = "".join(
        f'<a class="ditem{" on" if key == active else ""}" href="{href}"{" aria-current=page" if key == active else ""}>'
        f'{icon}<span>{label}</span>{extra}</a>' for key, href, icon, label, extra in items)
    theme = nav.theme if nav.theme in THEMES else "system"
    theme_attr = f' data-theme="{theme}"' if theme != "system" else ""
    if theme == "system":
        meta_theme = (f'<meta name="theme-color" content="{THEME_BG["light"]}" media="(prefers-color-scheme: light)">'
                      f'<meta name="theme-color" content="{THEME_BG["dark"]}" media="(prefers-color-scheme: dark)">')
    else:
        meta_theme = f'<meta name="theme-color" content="{THEME_BG[theme]}">'
    nxt = quote(nav.path or "/", safe="/")
    theme_links = "".join(
        f'<a href="/theme/{key}?next={nxt}" class="{"on" if key == theme else ""}" title="{label}" '
        f'aria-label="Darstellung: {label}">{icon}</a>'
        for key, label, icon in (("system", "System", ICON_MONITOR), ("light", "Hell", ICON_SUN), ("dark", "Dunkel", ICON_MOON)))
    foot = "".join(f"<span>{h(k)}</span><b>{h(v)}</b>" for k, v in nav.foot)
    foot_html = f'<div class="dstat">{foot}</div>' if foot else ""
    toast = f'<div class="toast" role="status">{ICON_OK}<span>{h(flash)}</span></div>' if flash else ""
    demo_pill = '<span class="demo-pill" title="Gemockte Daten – keine echten eBay-Aufrufe">Demo</span>' if demo else ""
    return f"""<!doctype html>
<html lang="de"{theme_attr}><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="light dark">
{meta_theme}
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="referrer" content="same-origin">
<title>{h(title)} · {APP_NAME}</title>
<link rel="icon" href="/favicon.svg" type="image/svg+xml">
<link rel="manifest" href="/manifest.webmanifest">
<style>{CSS}</style>
<noscript><style>.drawer{{position:static;transform:none;visibility:visible;width:auto;box-shadow:none}}.menu-btn,.dclose,.scrim{{display:none}}body{{padding-left:0}}</style></noscript>
</head>
<body>
<a class="skip" href="#main">Zum Inhalt springen</a>
<header class="top"><div class="top-inner">
 <button class="iconbtn menu-btn" type="button" aria-label="Menü öffnen" aria-controls="drawer" aria-expanded="false" data-menu>{ICON_MENU}</button>
 <div class="ptitle"><span>{h(title)}</span>{demo_pill}</div>
 <div class="hactions">{actions}</div>
</div></header>
<div class="scrim" data-menu-close></div>
<nav id="drawer" class="drawer" aria-label="Hauptmenü">
 <div class="dhead"><a class="brand" href="/">{LOGO}<span>eBay-<b>Radar</b></span></a>
  <button class="iconbtn dclose subtle" type="button" aria-label="Menü schließen" data-menu-close>{ICON_CLOSE}</button></div>
 <div class="dnav">{links}</div>
 <div class="dfoot">{foot_html}
  <div class="theme" role="group" aria-label="Darstellung">{theme_links}</div>
  <div class="dsrc">Daten über die offizielle eBay Browse API</div>
 </div>
</nav>
<main id="main">{banner}{body}</main>
{toast}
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


def delta_html(pct: float | None, *, compact: bool = False) -> str:
    """Abweichung vom Median des Auftrags. Grün ab 10 % günstiger – günstiger ist für Käufer gut."""
    if pct is None:
        return ""
    if abs(pct) < 1:
        text, title = "≈ Median", "entspricht dem Median"
    elif pct < 0:
        text, title = f"{abs(pct):.0f} % unter Median", f"{abs(pct):.0f} % günstiger als der Median"
    else:
        text, title = f"{pct:.0f} % über Median", f"{pct:.0f} % teurer als der Median"
    good = pct <= -10
    if compact:
        sign = "−" if pct < 0 else "+"
        return f'<span class="{"t-good" if good else "t-muted"}" title="{h(title)}">{sign}{abs(pct):.0f} %</span>'
    icon = ICON_DOWN if pct < 0 else ICON_UP
    return f'<span class="delta{" good" if good else ""}" title="{h(title)}">{icon}{h(text)}</span>'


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
        self._local = threading.local()  # aktuelle Anfrage je Thread

    # ----------------------------------------------------------------- Routing

    def handle(self, req: Request) -> Response:
        self._local.req = req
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
            body = _empty(ICON_ALERT, "Da ist etwas schiefgelaufen", "Interner Fehler – Details stehen im Log (Status-Seite).",
                          cta=("/", "Zur Übersicht"))
            return html_response(layout("Fehler", body, demo=self.demo), 500)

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
        mth = re.fullmatch(r"/theme/(system|light|dark)", p)
        if m == "GET" and mth:
            return self.set_theme(req, mth.group(1))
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
        return self._page("Nicht gefunden", _empty(ICON_SEARCH, "Seite nicht gefunden", "Diese Adresse gibt es nicht.",
                                                   cta=("/", "Zur Übersicht")), status=404)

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

    def _theme(self) -> str:
        req = getattr(self._local, "req", None)
        theme = _cookie(req, "theme") if req else ""
        return theme if theme in THEMES else "system"

    def set_theme(self, req: Request, theme: str) -> Response:
        nxt = req.q("next", "/")
        parts = urlsplit(nxt)
        nxt = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        if not re.fullmatch(r"/[A-Za-z0-9/_.=&%+-]*(\?[A-Za-z0-9/_.=&%+-]*)?", nxt) or nxt.startswith("//"):
            nxt = "/"
        resp = redirect(nxt)
        resp.headers["Set-Cookie"] = f"theme={theme}; Path=/; Max-Age=31536000; SameSite=Lax"
        return resp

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
        foot: list[tuple[str, str]] = []
        run = latest_run(cfg) or {}
        fin = parse_iso(run.get("finished_at"))
        if fin:
            foot.append(("Abruf", _when(fin) + (" ⚠" if run.get("status") == "error" else "")))
        ana = read_json(cfg.cache_dir / "last_analysis.json", default={}) or {}
        afin = parse_iso(ana.get("finished_at"))
        if afin and ana.get("status") in ("ok", "error"):
            foot.append(("KI-Analyse", _when(afin) + (" ⚠" if ana.get("status") == "error" else "")))
        usage = read_json(cfg.cache_dir / "api_usage.json", default={}) or {}
        if usage.get("date") == date.today().isoformat():
            foot.append(("API heute", f"{num(usage.get('api_calls', 0))} / {num(cfg.api.daily_call_limit)}"))
        req = getattr(self._local, "req", None)
        path = "/"
        if req is not None:
            query = urlencode({k: v[0] for k, v in req.query.items() if v and k != "msg"})
            path = req.path + (f"?{query}" if query else "")
        return NavInfo(offers=offers, tasks=f"{active} aktiv", status_level=level, foot=foot,
                       theme=self._theme(), path=path)

    def _page(self, title: str, body: str, *, active: str = "", actions: str = "", flash: str = "",
              status: int = 200, banner: bool = True) -> Response:
        checks = self._checks()
        banner_html = ""
        if banner:
            probs = problems(checks)
            if probs:
                first = probs[0]
                detail = first.detail or ""
                if len(probs) > 1:
                    detail = (detail + " · " if detail else "") + f"+{len(probs) - 1} weitere"
                icon = ICON_FAIL if first.level == "bad" else ICON_ALERT
                banner_html = (f'<a class="banner {first.level}" href="/status" role="status">'
                               f'<span class="bicon">{icon}</span><span class="btext"><b>{h(first.title)}</b>'
                               f'<small>{h(detail)}</small></span>{ICON_CHEV_RIGHT}</a>')
        return html_response(layout(title, body, active=active, flash=flash, demo=self.demo, actions=actions,
                                    nav=self._nav(checks), banner=banner_html), status)

    def _manifest(self) -> Response:
        data = {"name": APP_NAME, "short_name": APP_NAME, "start_url": "/", "display": "standalone",
                "background_color": "#f5f6f8", "theme_color": "#3366ff",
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
        cfg = self.config
        days = list_days(cfg)
        tasks = {t.id: t for t in load_tasks(cfg)}
        if not days:
            body = _empty(ICON_BOX, "Noch keine Daten",
                          "Der Abruf läuft täglich um 18:00, direkt danach bewertet die KI die Angebote.",
                          cta=("/tasks", "Suchaufträge ansehen"))
            return self._page("Angebote", body, active="offers")

        # Jeder Tab hat eigene Tage; ohne Auswahl zeigt jeder Tab seinen neuesten.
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

        market = MarketStore(cfg.state_dir / "market.json")
        for group in data.values():
            for o in group:
                entry = market.on(o.search_id or "", o.day)
                if entry:
                    o.market_median = entry.get("median_eur")
                    o.market_delta = delta_pct(o.total_eur, o.market_median)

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
        seg = '<nav class="segmented" aria-label="Ansicht">' + "".join(
            f'<a href="{h(link(tab=key, task="", day=""))}" class="{"on" if key == tab else ""}"'
            f'{" aria-current=page" if key == tab else ""}>{label}<span class="cnt">{len(data[key])}</span></a>'
            for key, label in tab_labels) + "</nav>"
        day_opts = "".join(f'<option value="{d}"{" selected" if d == day else ""}>{_day_label(d)}</option>' for d in days)
        sort_opts = "".join(
            f'<option value="{k}"{" selected" if k == sort else ""}>{v}</option>'
            for k, v in (("auto", "Rangliste" if tab == "gems" else "Empfohlen"), ("price", "Gesamtpreis"),
                         ("unit", "Preis je Einheit"), ("ends", "Endet bald")))
        filters = (f'<form class="filters" method="get" action="/">'
                   f'<input type="hidden" name="tab" value="{h(tab)}"><input type="hidden" name="task" value="{h(task)}">'
                   f'<input type="hidden" name="view" value="{h(view)}">'
                   f'<label class="select">{ICON_CAL}<select name="day" aria-label="Tag" data-autosubmit>{day_opts}</select>'
                   f'{ICON_CHEV_DOWN}</label>'
                   f'<label class="select">{ICON_SORT}<select name="sort" aria-label="Sortierung" data-autosubmit>{sort_opts}'
                   f'</select>{ICON_CHEV_DOWN}</label>'
                   f'<noscript><button class="btn">Anzeigen</button></noscript></form>')
        toggle = ('<div class="viewtoggle" role="group" aria-label="Darstellung">'
                  f'<a href="{h(link(view="cards"))}" class="{"on" if view == "cards" else ""}" title="Karten" '
                  f'aria-label="Karten" aria-pressed="{str(view == "cards").lower()}">{ICON_CARDS}</a>'
                  f'<a href="{h(link(view="list"))}" class="{"on" if view == "list" else ""}" title="Kompakte Liste" '
                  f'aria-label="Kompakte Liste" aria-pressed="{str(view == "list").lower()}">{ICON_LIST}</a></div>')
        chips = ""
        if len(task_ids) > 1:
            chips = ('<nav class="chips" aria-label="Suchauftrag">'
                     f'<a href="{h(link(task=""))}" class="{"" if task else "on"}">Alle<span class="n">{len(data[tab])}</span></a>'
                     + "".join(f'<a href="{h(link(task=tid))}" class="{"on" if tid == task else ""}">'
                               f'{h(tasks[tid].label if tid in tasks else tid)}<span class="n">{counts[tid]}</span></a>'
                               for tid in task_ids) + "</nav>")

        def render(group: list[Offer], show_task: bool) -> str:
            if view == "list":
                return '<div class="list">' + "".join(_offer_row(o, tasks, show_task=show_task) for o in group) + "</div>"
            return '<div class="cards">' + "".join(_offer_card(o, tasks, show_task=show_task) for o in group) + "</div>"

        if not offers:
            e_title, e_text = _empty_text(tab, data)
            content = _empty(ICON_OK if tab != "gems" else ICON_BOX, e_title, e_text)
        elif task or len(task_ids) <= 1:
            content = render(_sort_offers(offers, sort), show_task=not task and len(task_ids) > 1)
        else:
            # "Alle": je Suchauftrag eine eigene Rangliste
            parts = []
            for tid in task_ids:
                group = _sort_offers([o for o in offers if o.search_id == tid], sort)
                label = tasks[tid].label if tid in tasks else tid
                note = f"Top {len(group)}" if tab == "gems" else f"{len(group)} Angebot{'' if len(group) == 1 else 'e'}"
                med = group[0].market_median if group else None
                if med:
                    note += f" · Median {eur(med, digits=0)}"
                parts.append(f'<section class="group"><header class="ghead"><div><h2>{h(label)}</h2><p>{h(note)}</p></div>'
                             f'<a class="glink" href="{h(link(task=tid))}">Nur diese{ICON_CHEV_RIGHT}</a></header>'
                             + render(group, show_task=False) + "</section>")
            content = "".join(parts)
        body = f'<div class="toolbar">{seg}{filters}</div>{chips}{_insights(tab, offers)}{content}'
        resp = self._page("Angebote", body, active="offers", actions=toggle)
        if view_param in VIEWS:
            resp.headers["Set-Cookie"] = f"view={view_param}; Path=/; Max-Age=31536000; SameSite=Lax"
        return resp

    # ----------------------------------------------------------------- Aufträge

    def page_tasks(self, req: Request) -> Response:
        tasks = load_tasks(self.config)
        market = MarketStore(self.config.state_dir / "market.json")
        add = (f'<a class="iconbtn primary" href="/tasks/new" aria-label="Neuer Suchauftrag" title="Neuer Suchauftrag">'
               f'{ICON_PLUS}</a>')
        if tasks:
            active = [t for t in tasks if t.is_active()]
            est = sum(t.estimated_calls() for t in active)
            noun = "Suchauftrag" if len(tasks) == 1 else "Suchaufträge"
            lead = f'<p class="lead">{len(tasks)} {noun} · {len(active)} aktiv · ≈ {est} API-Calls pro Lauf</p>'
            body = lead + '<div class="list">' + "".join(_task_row(t, self.config, market) for t in tasks) + "</div>"
        else:
            body = _empty(ICON_SEARCH, "Noch keine Suchaufträge",
                          "Lege fest, wonach eBay-Radar täglich suchen soll – von der Festplatte bis zum Auto.",
                          cta=("/tasks/new", "Ersten Suchauftrag anlegen"))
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
        tile = ""
        actions = ""
        if tid:
            tile = _market_tile(MarketStore(self.config.state_dir / "market.json"), tid)
            actions = (f'<a class="iconbtn" href="/tasks/{h(tid)}/preview" aria-label="Vorschau (Live-Suche)" '
                       f'title="Vorschau (Live-Suche)">{ICON_EYE}</a>')
        form = _task_form(values, errors or {}, original_id=tid, config=self.config)
        title = "Suchauftrag bearbeiten" if tid else "Neuer Suchauftrag"
        return self._page(title, f'<div class="formwrap">{tile}{form}</div>', active="tasks", actions=actions,
                          status=400 if errors else 200)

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
        back = (f'<a class="iconbtn" href="/tasks/{h(spec.id)}/edit" aria-label="Bearbeiten" title="Bearbeiten">'
                f'{ICON_EDIT}</a>')
        lead = (f'<p class="lead"><b style="color:var(--text)">{h(spec.label)}</b> · Live-Suche ohne Detailabruf · '
                f'ca. {calls} API-Calls · es wird nichts gespeichert</p>')
        try:
            client = self._client()
        except ConfigError as exc:
            body = lead + _empty(ICON_ALERT, "Vorschau nicht möglich", str(exc),
                                 cta=(f"/tasks/{spec.id}/edit", "Zurück zum Auftrag"))
            return self._page("Vorschau", body, active="tasks", actions=back)
        try:
            found = run_search(client, spec, country=self.config.country,
                               zip_code=None if self.config.zip_is_placeholder else self.config.zip_code)
        except EbayApiError as exc:
            body = lead + f'<div class="error">{ICON_ALERT}<span>Suche fehlgeschlagen: {h(str(exc))}</span></div>'
            return self._page("Vorschau", body, active="tasks", actions=back)
        result = prefilter(found, spec, self.config.prefilter)
        chosen = {id(i) for i in select_candidates(result.kept, spec.detail_candidates)}
        reasons: dict[str, list[dict[str, Any]]] = {}
        for r in result.rejected:
            reasons.setdefault(r["reason"], []).append(r)
        stats = ('<div class="insights">'
                 + _insight(ICON_SEARCH, "Treffer", str(len(found)), "über alle Suchbegriffe")
                 + _insight(ICON_CHECK, "Nach Vorfilter", str(len(result.kept)), f"{len(result.rejected)} aussortiert")
                 + _insight(ICON_SPARK, "An die KI", str(len(chosen)), f"höchstens {spec.detail_candidates}")
                 + "</div>")
        if result.kept:
            kept = '<div class="list">' + "".join(_summary_row(i, id(i) in chosen) for i in result.kept) + "</div>"
        else:
            kept = _empty(ICON_FAIL, "Nichts übrig", "Kein Treffer hat den Vorfilter überstanden.")
        rej_parts = []
        for k, v in sorted(reasons.items(), key=lambda kv: -len(kv[1])):
            items = "".join(
                f'<li><a href="{h(x.get("ebay_url") or "#")}" target="_blank" rel="noopener noreferrer">'
                f'{h(x.get("title") or "")}</a> <span>{eur(x.get("price_eur"))} · {h(x.get("detail") or "")}</span></li>'
                for x in v)
            rej_parts.append(f'<details class="card rej"><summary><b>{h(REASON_LABELS.get(k, k))}</b>'
                             f'<span class="n">{len(v)}</span>{ICON_CHEV_DOWN}</summary><ul>{items}</ul></details>')
        rej_html = "".join(rej_parts) or '<p class="lead">Nichts aussortiert.</p>'
        body = (f'{lead}{stats}<h2 class="section-h">Durch den Filter gekommen</h2>{kept}'
                f'<h2 class="section-h">Aussortiert ({len(result.rejected)})</h2>{rej_html}')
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

        icons = {"ok": ICON_OK, "warn": ICON_ALERT, "bad": ICON_FAIL, "info": ICON_INFO}
        checks_html = "".join(
            f'<div class="check {h(c.level)}">{icons.get(c.level, ICON_INFO)}<div><b>{h(c.title)}</b>'
            + (f'<span class="d">{h(c.detail)}</span>' if c.detail else "") + "</div></div>" for c in self._checks())

        def kv(rows: list[tuple[str, str]]) -> str:
            return "<dl class='kv'>" + "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows) + "</dl>"

        ok_badge, bad_badge = '<span class="state ok">ok</span>', '<span class="state bad">fehlgeschlagen</span>'
        run_html = "<p class='lead' style='margin:4px 0 0'>Noch kein Abruf.</p>"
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

        ana_html = "<p class='lead' style='margin:4px 0 0'>Noch keine Analyse.</p>"
        if ana:
            fin = parse_iso(ana.get("finished_at"))
            state = {"ok": ok_badge, "error": bad_badge,
                     "nothing": '<span class="state">nichts zu tun</span>'}.get(str(ana.get("status")), "–")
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
        plan = kv([("18:00", "aufräumen → abrufen → KI-Analyse"), ("21:00", "Wächter meldet, wenn etwas fehlt"),
                   ("Umgebung", f"{h(cfg.api.environment)} · {h(cfg.api.marketplace_id)} · PLZ {zip_txt}")])
        body = f"""<div class="card checks">{checks_html}</div>
<div class="tiles">
 <div class="card tile"><div class="tl">API-Calls heute</div>
  <div class="tv">{num(calls)} <small>/ {num(limit)}</small></div>
  <div class="meter"><i style="width:{max(pct, 1)}%"></i></div>
  <div class="ts">Geschätzt pro Lauf: {est} Calls ({est_pct} % des Tageslimits) · Token-Anfragen {usage.get('token_requests', 0)} / {cfg.api.daily_token_limit}</div></div>
 <div class="card tile"><div class="tl">Letzter Abruf</div>{run_html}</div>
 <div class="card tile"><div class="tl">Letzte KI-Analyse (Claude-CLI)</div>{ana_html}</div>
 <div class="card tile"><div class="tl">Zeitplan (Cron, Europe/Berlin)</div>{plan}</div>
</div>
<details class="card logbox"><summary>Log – letzte 60 Zeilen{ICON_CHEV_DOWN}</summary><pre class="log">{h(log_tail) or 'Noch keine Log-Einträge.'}</pre></details>"""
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
    return prefix or f"{wd}, {dd:%d.%m.}"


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


def _empty_text(tab: str, data: dict[str, list[Offer]]) -> tuple[str, str]:
    if tab == "gems":
        if data["inbox"]:
            return ("Analyse steht noch aus",
                    "Für diesen Tag gibt es noch keine KI-Bewertung – bis dahin unter „Neu“ stöbern.")
        return ("Keine Empfehlungen", "Für diesen Tag hat die KI nichts empfohlen.")
    if tab == "inbox":
        return ("Alles analysiert", "Keine offenen Angebote – die KI hat alles bewertet.")
    return ("Nichts aussortiert", "Für diesen Tag wurde nichts aussortiert.")


def _empty(icon: str, title: str, text: str, *, cta: tuple[str, str] | None = None) -> str:
    button = f'<a class="btn primary" href="{h(cta[0])}">{h(cta[1])}</a>' if cta else ""
    return f'<div class="empty"><div class="eicon">{icon}</div><h3>{h(title)}</h3><p>{h(text)}</p>{button}</div>'


def _insight(icon: str, label: str, value: str, sub: str = "", cls: str = "") -> str:
    sub_html = f'<div class="is" title="{h(sub)}">{h(sub)}</div>' if sub else ""
    return (f'<div class="insight"><div class="il">{icon}{h(label)}</div>'
            f'<div class="iv {cls}">{h(value)}</div>{sub_html}</div>')


def _insights(tab: str, offers: list[Offer]) -> str:
    """Kennzahlen-Leiste über der Liste – je Ansicht die Zahlen, die zählen."""
    if not offers:
        return ""
    tiles: list[str] = []
    if tab == "rejected":
        cats = Counter(CATEGORY_LABELS.get(o.category or "", o.category or "Sonstiges") for o in offers)
        top, n = cats.most_common(1)[0]
        tiles.append(_insight(ICON_FAIL, "Aussortiert", str(len(offers)), f"meist {top} ({n})"))
        flagged = sum(1 for o in offers if o.category == "fake")
        tiles.append(_insight(ICON_ALERT, "Fake-Verdacht", str(flagged), "von der KI erkannt", "warn" if flagged else ""))
        return '<div class="insights">' + "".join(tiles) + "</div>"
    if tab == "gems":
        buy = sum(1 for o in offers if o.verdict == "kaufen")
        tiles.append(_insight(ICON_SPARK, "Kaufempfehlungen", str(buy), f"von {len(offers)} Empfehlungen"))
    else:
        tiles.append(_insight(ICON_BOX, "Neu", str(len(offers)), "warten auf die KI-Analyse"))
    deltas = [o for o in offers if o.market_delta is not None]
    best = min(deltas, key=lambda o: o.market_delta or 0) if deltas else None
    if best is not None and (best.market_delta or 0) < -0.5:
        tiles.append(_insight(ICON_DOWN, "Beste Ersparnis", f"−{abs(best.market_delta or 0):.0f} %", best.title,
                              "good" if (best.market_delta or 0) <= -10 else ""))
    else:
        tiles.append(_insight(ICON_DOWN, "Beste Ersparnis", "–", "noch kein Vergleichspreis"))
    soon = [o for o in offers if o.is_auction and ends_short(o.ends_at)[1] in ("warn", "bad")]
    soonest = min(soon, key=lambda o: o.ends_at or "") if soon else None
    tiles.append(_insight(ICON_CLOCK, "Auktionen < 24 h", str(len(soon)),
                          f"nächste in {ends_short(soonest.ends_at)[0]}" if soonest else "keine endet bald",
                          "warn" if soon else ""))
    if tab == "inbox":
        dup = sum(1 for o in offers if o.photo_duplicates)
        tiles.append(_insight(ICON_CAMERA, "Foto-Warnungen", str(dup),
                              "gleiches Foto bei anderem Verkäufer" if dup else "keine Auffälligkeiten", "warn" if dup else ""))
    else:
        new = sum(1 for o in offers if o.first_seen and o.first_seen == o.day)
        tiles.append(_insight(ICON_TAG, "Neu an dem Tag", str(new), "erstmals gesehen"))
    return '<div class="insights">' + "".join(tiles) + "</div>"


def _ext_link(url: str, inner: str, cls: str = "") -> str:
    return f'<a href="{h(url)}" target="_blank" rel="noopener noreferrer" class="{cls}">{inner}</a>'


def _chip(label: str, value: str, cls: str = "") -> str:
    return _attr(label, value, cls)


def _hint_class(hint: dict[str, Any]) -> str:
    return {"bad": "bad", "warn": "warn"}.get(str(hint.get("flag") or ""), "")


def _attr(label: str, value: str, cls: str = "") -> str:
    return f'<span class="attr {cls}"><span class="k">{h(label)}</span><b>{h(value)}</b></span>'


def _fact(icon: str, text: str, cls: str = "") -> str:
    return f'<span class="fact {cls}" title="{h(text)}">{icon}<span>{h(text)}</span></span>'


def _offer_card(o: Offer, tasks: dict[str, SearchSpec], *, show_task: bool = True) -> str:
    """Angebotskarte – für alle Produktarten gleich aufgebaut:

    Bild (nie beschnitten, vor unscharfem Hintergrund) mit Glas-Badges · Titel · KI-Kurzfazit · Preis mit
    Median-Abweichung · Eigenschaften (KI-bewertet bzw. Vorauswertung) · KI-Analyse zum Aufklappen · Fakten-Fußzeile.
    """
    url = h(o.ebay_url)
    tl: list[str] = []
    tr: list[str] = []
    if o.rank:
        tl.append(f'<span class="tag rank">#{o.rank}</span>')
    if o.verdict:
        tl.append(f'<span class="tag"><i class="{"good" if o.verdict == "kaufen" else "warn"}"></i>'
                  f'{h(o.verdict.capitalize())}</span>')
    if o.kind == "rejected" and o.category:
        tl.append(f'<span class="tag"><i class="bad"></i>{h(CATEGORY_LABELS.get(o.category, o.category))}</span>')
    if o.is_auction:
        txt, cls = ends_short(o.ends_at)
        tr.append(f'<span class="tag {cls}" title="{h(ends_text(o.ends_at)[0])}">{ICON_CLOCK}{h(txt or "Auktion")}</span>')
    elif o.first_seen and o.first_seen == o.day:
        tr.append('<span class="tag">Neu</span>')
    imgs = ""
    if o.image:
        src = h(o.image)
        imgs = (f'<img class="bg" src="{src}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer">'
                f'<img class="fg" src="{src}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer" '
                'onerror="this.parentNode.classList.add(&#39;noimg&#39;)">')
    media = (f'<a class="media" href="{url}" target="_blank" rel="noopener noreferrer" tabindex="-1" aria-hidden="true">'
             f'<span class="ph">{ICON_IMAGE}</span>{imgs}'
             f'<span class="ovl tl">{"".join(tl)}</span><span class="ovl tr">{"".join(tr)}</span></a>')

    was = ""
    if len(o.price_history) >= 2:
        prev, cur = o.price_history[-2].get("total_eur"), o.price_history[-1].get("total_eur")
        if prev and cur and cur < prev - 0.005:
            was = f'<s class="was" title="Preis gesenkt">{money(prev)}</s>'
    unit = f'<span class="unit">{unit_text(o.unit_price)}</span>' if o.unit_price else ""
    price = f'<div class="oprice"><span class="amount">{money(o.total_eur)}</span>{was}{unit}{delta_html(o.market_delta)}</div>'
    headline = f'<p class="headline">{ICON_SPARK}<span>{h(o.headline)}</span></p>' if o.headline else ""

    chips: list[str] = []
    if o.attributes:
        chips = [_attr(a["label"], a["value"], RATING_CLASS.get(a["rating"], "")) for a in o.attributes[:MAX_CHIPS]]
    elif o.hints:
        ordered = sorted(o.hints, key=lambda x: 0 if x.get("flag") else 1)
        chips = [_attr(str(x.get("label", "")), str(x.get("display", "")), _hint_class(x)) for x in ordered[:MAX_CHIPS]]
    attrs = f'<div class="attrs">{"".join(chips)}</div>' if chips else ""
    reason = (f'<div class="reasonbox">{ICON_FAIL}<span>{h(o.reason)}</span></div>'
              if o.kind == "rejected" and o.reason else "")

    more = ""
    if o.kind == "gem" and (o.reasoning or o.attributes or o.risks):
        rows = "".join(f'<dt>{h(a["label"])}</dt><dd class="{RATING_CLASS.get(a["rating"], "")}">{h(a["value"])}'
                       + (f" – {h(a['note'])}" if a.get("note") else "") + "</dd>" for a in o.attributes)
        reasoning = f"<p>{h(o.reasoning)}</p>" if o.reasoning else ""
        table = f'<dl class="kv">{rows}</dl>' if rows else ""
        risks = ('<ul class="risks">' + "".join(f"<li>{ICON_ALERT}<span>{h(r)}</span></li>" for r in o.risks) + "</ul>"
                 if o.risks else "")
        score = f'<span class="sc">· Score {o.score}</span>' if o.score is not None else ""
        more = (f'<details class="more"><summary>{ICON_SPARK}<span>KI-Analyse</span>{score}{ICON_CHEV_DOWN}</summary>'
                f'<div class="mbody">{reasoning}{table}{risks}</div></details>')
    elif o.kind == "inbox" and len(o.hints) > MAX_CHIPS:
        rows = "".join(f'<dt>{h(str(x.get("label", "")))}</dt><dd class="{_hint_class(x)}">{h(str(x.get("display", "")))}</dd>'
                       for x in o.hints)
        more = (f'<details class="more"><summary>{ICON_LIST}<span>Alle erkannten Eigenschaften</span>{ICON_CHEV_DOWN}</summary>'
                f'<div class="mbody"><dl class="kv">{rows}</dl>'
                '<p class="small">Automatisch gelesen – noch nicht von der KI geprüft.</p></div></details>')

    facts: list[str] = []
    task_label = tasks[o.search_id].label if o.search_id in tasks else (o.search_id or "")
    if show_task and task_label:
        facts.append(_fact(ICON_SEARCH, task_label))
    if o.seller_type:
        business = o.seller_type == "BUSINESS"
        facts.append(_fact(ICON_STORE if business else ICON_USER, "Händler" if business else "Privat"))
    if o.returns_accepted is True:
        facts.append(_fact(ICON_RETURN, "Rücknahme"))
    elif o.returns_accepted is False:
        facts.append(_fact(ICON_RETURN, "Keine Rücknahme"))
    if o.kind == "inbox" and o.shipping_eur is not None:
        free = o.shipping_eur == 0
        facts.append(_fact(ICON_TRUCK, "Versandkostenfrei" if free else f"+{eur(o.shipping_eur)} Versand", "good" if free else ""))
    if o.coupon and o.coupon.get("amount_eur"):
        facts.append(_fact(ICON_TICKET, f"−{eur(o.coupon['amount_eur'])} Gutschein", "good"))
    for risk in o.risks[:1]:
        facts.append(_fact(ICON_ALERT, risk, "warn"))
    foot = (f'<div class="ofoot"><div class="facts">{"".join(facts)}</div>'
            f'<a class="ext" href="{url}" target="_blank" rel="noopener noreferrer">eBay{ICON_EXT}</a></div>')
    return (f'<article class="offer">{media}<div class="obody">'
            f'<h3 class="otitle"><a href="{url}" target="_blank" rel="noopener noreferrer">{h(o.title)}</a></h3>'
            f'{headline}{price}{attrs}{reason}{more}{foot}</div></article>')


def _offer_row(o: Offer, tasks: dict[str, SearchSpec], *, show_task: bool = True) -> str:
    """Kompakte Listenzeile – die ganze Zeile ist der Link zu eBay.

    Zeile 1: Bild | Titel (einzeilig)                     | Gesamtpreis
    Zeile 2:      | Rang · Urteil · Median · Auktion · Eigenschaften | Preis je Einheit / Versand
    """
    img = ""
    if o.image:
        img = (f'<img src="{h(o.image)}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer" '
               'onerror="this.remove()">')
    meta: list[str] = []
    if show_task and o.search_id:
        meta.append(f'<span class="rtask">{h(tasks[o.search_id].label if o.search_id in tasks else o.search_id)}</span>')
    if o.rank:
        title = f"Rang {o.rank}" + (f" – {o.verdict}" if o.verdict else "")
        meta.append(f'<span class="rank {h(o.verdict or "")}" title="{h(title)}">{o.rank}</span>')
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
            meta.append(f'<span class="dot {_hint_class(x)}">{h(str(x.get("label", "")))} '
                        f'<b>{h(str(x.get("display", "")))}</b></span>')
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
    return (f'<a class="row" href="{h(o.ebay_url)}" target="_blank" rel="noopener noreferrer">'
            f'<span class="rimg">{ICON_IMAGE}{img}</span>'
            f'<span class="rt">{h(o.title)}</span>'
            f'<span class="rp">{drop}{money(o.total_eur)}</span>'
            f'<span class="rm">{"".join(meta)}</span>'
            f'<span class="rs">{sub}</span></a>')


def _summary_row(item: dict[str, Any], chosen: bool) -> str:
    """Listenzeile für die Vorschau (Suchtreffer ohne Details)."""
    url = item.get("itemWebUrl") or "#"
    img_url = (item.get("image") or {}).get("imageUrl")
    img = (f'<img src="{h(img_url)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.remove()">'
           if img_url else "")
    ship, total = summary_shipping(item), summary_total(item)
    meta: list[str] = []
    if chosen:
        meta.append('<span class="t-acc">→ an die KI</span>')
    if is_auction(item):
        txt, cls = ends_short(item.get("itemEndDate"))
        meta.append(f'<span class="t-{cls or "muted"}">⏱ {h(txt) or "Auktion"}</span>')
    if item.get("condition"):
        meta.append(f'<span>{h(item["condition"])}</span>')
    if item.get("_brand"):
        meta.append(f'<span class="dot">{h(item["_brand"])}</span>')
    ship_txt = "Versand ?" if ship is None else ("inkl. Versand" if ship == 0 else f"+{eur(ship)} Vers.")
    return (f'<a class="row" href="{h(url)}" target="_blank" rel="noopener noreferrer">'
            f'<span class="rimg">{ICON_IMAGE}{img}</span><span class="rt">{h(item.get("title") or "")}</span>'
            f'<span class="rp">{money(total)}</span><span class="rm">{"".join(meta)}</span><span class="rs">{ship_txt}</span></a>')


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
                f'<span class="jv">Median <b>{eur(last["median_eur"], digits=0)}</b></span>'
                f'{_trend_html(market.trend_pct(t.id), " / 30 T.")}'
                f'<span>{last.get("count", "?")} Angebote</span></span>')
    label = h(t.label)
    return f"""<div class="jrow">
 <a class="jmain" href="/tasks/{h(t.id)}/edit">
  <span class="sdot {state}" title="{h(state_txt or 'aktiv')}"></span><span class="jt">{label}</span>
  <span class="jm">{h(" · ".join(parts))}</span>
  {stat}
 </a>
 <a class="iconbtn subtle" href="/tasks/{h(t.id)}/edit" aria-label="{label} bearbeiten" title="Bearbeiten">{ICON_EDIT}</a>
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
        unit = f"<small> · {eur(last['unit_median'])}/{h(unit_name)}</small>"
    label = f"Median-Verlauf über {len(hist)} Tage, aktuell {eur(last['median_eur'])}"
    trend = _trend_html(market.trend_pct(task_id), " in 30 Tagen") or "noch kein Verlauf"
    return (f'<div class="card markettile"><div class="lbl">Vergleichspreis (Median)</div>'
            f'{sparkline([e["median_eur"] for e in hist], label=label, width=150, height=48)}'
            f'<div class="v">{money(last["median_eur"])}{unit}</div>'
            f'<div class="d">{trend} · unteres Quartil {eur(last.get("p25_eur"))} · {last.get("count", "?")} Angebote '
            f'nach Vorfilter am {de_date(last["date"])}</div></div>')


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

    def choice(name: str, value: str, label: str, on: bool) -> str:
        return (f'<label class="choice"><input type="checkbox" name="{name}" value="{value}"{checked(on)}>'
                f'<span>{ICON_CHECK}{h(label)}</span></label>')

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
    cond_choices = "".join(choice("conditions", k, lbl, k in conds) for k, lbl in CONDITION_LABELS.items())
    general_err = ""
    if errors:
        unknown = [e for k, e in errors.items() if k == "id"]
        msg = "; ".join(unknown) if unknown else "Bitte die markierten Felder prüfen."
        general_err = f'<div class="error">{ICON_ALERT}<span>{h(msg)}</span></div>'
    zip_hint = ("<b>Achtung:</b> location.zip in config.yaml ist noch nicht gesetzt – ohne PLZ wird der Radius ignoriert."
                if config.zip_is_placeholder else f"Um deine PLZ {h(config.zip_code)}.")
    adv_open = " open" if any(k in errors for k in ("max_results", "detail_candidates", "profile")) else ""
    formats = (choice("buying_options", "FIXED_PRICE", "Sofort-Kaufen", "FIXED_PRICE" in opts)
               + choice("buying_options", "AUCTION", "Auktionen", "AUCTION" in opts))
    queries = h(chr(10).join(v.get("queries") or []))
    excludes = h(", ".join(v.get("extra_excludes") or []))
    return f"""{general_err}
<form class="form" method="post" action="/tasks/save" novalidate>
<input type="hidden" name="original_id" value="{h(original_id or '')}">
<section class="fsec"><div class="fcard">
 <label class="switchrow"><span><b>Aktiv</b><small>Wird täglich um 18:00 gesucht und von der KI bewertet</small></span>
  <input type="checkbox" class="switch" role="switch" name="enabled" value="1"{checked(bool(v.get('enabled', True)))}></label>
</div></section>
<section class="fsec"><h3>Suche</h3><div class="fcard">
 <label class="field"><span class="flabel">Name {err('label')}</span>
  <input name="label" value="{val('label')}" placeholder="z. B. Waschmaschine bis 400 €" maxlength="80" autocomplete="off"></label>
 <label class="field"><span class="flabel">Suchbegriffe {err('queries')}</span>
  <textarea name="queries" rows="3" placeholder="4tb hdd sata&#10;waschmaschine 8kg&#10;golf 7 tsi" autocapitalize="off" spellcheck="false">{queries}</textarea>
  <span class="fhint">Eine Variante pro Zeile – die Treffer werden zusammengeführt. Alle Wörter einer Zeile müssen vorkommen.</span></label>
 <div class="field"><span class="flabel">Kategorien {err('category_ids')}</span>
  <div class="catpick" data-catpick>
   <div class="cat-chosen">{chosen}</div>
   <div class="searchrow"><span class="sinput">{ICON_SEARCH}<input type="search" class="cat-q" placeholder="Kategorie suchen" aria-label="Kategorie suchen" autocomplete="off"></span>
    <button type="button" class="btn cat-go">Suchen</button></div>
   <div class="catres" role="list"></div>
  </div>
  <span class="fhint">Leer = alle Kategorien. Tippe auf einen Vorschlag – mehrere sind möglich.</span></div>
</div></section>
<section class="fsec"><h3>Preis &amp; Angebot</h3><div class="fcard">
 <div class="row2">
  <label class="field"><span class="flabel">Preis von {err('price_min_eur')}</span>
   <span class="affix"><input name="price_min_eur" inputmode="decimal" value="{val('price_min_eur')}" placeholder="0"><em>€</em></span></label>
  <label class="field"><span class="flabel">bis {err('price_max_eur')}</span>
   <span class="affix"><input name="price_max_eur" inputmode="decimal" value="{val('price_max_eur')}" placeholder="beliebig"><em>€</em></span></label>
 </div>
 <span class="fhint" style="margin-top:-8px">Artikelpreis ohne Versand. Eine Untergrenze hält Zubehör wie Kabel, Hüllen oder Ersatzteile aus den günstigsten Treffern.</span>
 <div class="field"><span class="flabel">Angebotsformat {err('buying_options')}</span><div class="choices">{formats}</div></div>
 <label class="field"><span class="flabel">Auktionen nur, wenn sie enden innerhalb von {err('auction_ends_within_hours')}</span>
  <span class="affix"><input name="auction_ends_within_hours" inputmode="numeric" value="{val('auction_ends_within_hours')}"><em>Std.</em></span></label>
 <div class="field"><span class="flabel">Zustand {err('conditions')}</span><div class="choices">{cond_choices}</div>
  <span class="fhint">Defekte Ware und Ersatzteile werden immer aussortiert.</span></div>
</div></section>
<section class="fsec"><h3>Abholung &amp; Laufzeit</h3><div class="fcard">
 <label class="field"><span class="flabel">Nur Abholung im Umkreis von {err('pickup_radius_km')}</span>
  <span class="affix"><input name="pickup_radius_km" inputmode="numeric" value="{val('pickup_radius_km')}" placeholder="leer = Versand"><em>km</em></span>
  <span class="fhint">Sinnvoll für Großes wie Waschmaschine oder Auto. {zip_hint}</span></label>
 <label class="field"><span class="flabel">Suchen bis einschließlich {err('ends_on')}</span>
  <input type="date" name="ends_on" value="{val('ends_on')}">
  <span class="fhint">Leer = unbegrenzt. Danach pausiert der Auftrag automatisch.</span></label>
</div></section>
<section class="fsec"><h3>Hinweise für die KI</h3><div class="fcard">
 <label class="field"><textarea name="notes" rows="3" maxlength="1000" aria-label="Hinweise für die KI" placeholder="z. B. unter 150.000 km, unfallfrei · mind. Effizienzklasse B · nur CMR, SMART prüfen">{val('notes')}</textarea>
  <span class="fhint">Worauf soll die Analyse achten? Die KI wählt dazu passende Eigenschaften und bewertet sie.</span></label>
</div></section>
<section class="fsec"><details class="fcard adv"{adv_open}><summary>Erweitert{ICON_CHEV_DOWN}</summary><div class="advbody">
 <label class="field"><span class="flabel">Filterprofil {err('profile')}</span>
  <span class="select plain"><select name="profile">{prof_opts}</select>{ICON_CHEV_DOWN}</span>
  <span class="fhint">Regeln, die vor der KI offensichtlichen Müll aussortieren.{prof_help}</span></label>
 <div class="row2">
  <label class="field"><span class="flabel">Treffer betrachten {err('max_results')}</span>
   <input name="max_results" inputmode="numeric" value="{val('max_results')}"><span class="fhint">günstigste N (1–200)</span></label>
  <label class="field"><span class="flabel">An die KI {err('detail_candidates')}</span>
   <input name="detail_candidates" inputmode="numeric" value="{val('detail_candidates')}"><span class="fhint">Detailabrufe (1–50)</span></label>
 </div>
 <label class="field"><span class="flabel">Kategorie-IDs von Hand</span>
  <input name="category_custom" inputmode="numeric" value="" placeholder="z. B. 56083"><span class="fhint">Zusätzlich zur Auswahl oben, mehrere mit Komma.</span></label>
 <label class="field"><span class="flabel">Zusätzliche Ausschlusswörter</span>
  <input name="extra_excludes" value="{excludes}" autocapitalize="off" placeholder="z. B. Laptop, Hülle"><span class="fhint">Komma-getrennt.</span></label>
 <label class="switchrow"><span><b>Nur bekannte Marken</b><small>Wirkt nur bei Profilen mit Markenliste (z. B. Festplatten)</small></span>
  <input type="checkbox" class="switch" role="switch" name="require_known_brand" value="1"{checked(bool(v.get('require_known_brand', True)))}></label>
</div></details></section>
<div class="formbar"><a class="btn" href="/tasks">Abbrechen</a><button class="btn primary" type="submit">Speichern</button></div>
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
                "Referrer-Policy": "same-origin",  # no-referrer => Browser senden Origin: null bei POST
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
