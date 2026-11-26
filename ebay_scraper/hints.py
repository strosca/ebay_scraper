"""Vorauswertung von Produkteigenschaften je Produktart (ungeprüft – die KI verifiziert).

Erkennt die Produktart aus Kategoriepfad, Merkmalen und Text und zieht dazu passende Werte:

- allgemein (immer): Marke, Modell/Herstellernummer, Baujahr, Garantie, Rechnung, OVP
- festplatte: Kapazität, Betriebsstunden, Einschaltvorgänge, Sektorwerte, Modellnummer, CMR/SMR
- fahrzeug: Kilometerstand, Erstzulassung, HU, Leistung, Kraftstoff, Getriebe, Vorbesitzer
- haushaltsgeraet: Energieeffizienzklasse, Fassungsvermögen, Schleuderdrehzahl

Ergebnis: ``{"kinds": [...], "fields": [{key, label, value, display, source, flag}]}``.
``flag`` ist "bad", wenn der Wert offensichtlich ein Warnsignal ist (z. B. Pending Sectors > 0).
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any, Callable

from .filters import detect_capacity


@dataclass
class Hint:
    key: str
    label: str
    value: Any
    display: str
    source: str          # titel | beschreibung | merkmale
    flag: str | None = None


def _int(text: str) -> int:
    return int(re.sub(r"[.,'  ]", "", text))


def _fmt_int(n: int) -> str:
    return f"{n:,}".replace(",", ".")


_NUM = r"(\d{1,3}(?:[.,' ]\d{3})+|\d+)"
_GAP = r"[^\d\n]{0,30}?"


def _find(patterns: list[re.Pattern[str]], text: str) -> str | None:
    for pat in patterns:
        m = pat.search(text)
        if m:
            return m.group(1)
    return None


def _aspect(aspects: dict[str, str], *names: str, exact: tuple[str, ...] = (),
            exclude: tuple[str, ...] = ()) -> str | None:
    """Erstes Merkmal, dessen Name einen der Begriffe enthält (bzw. genau einem aus ``exact`` entspricht)."""
    for key, value in aspects.items():
        k = key.lower().strip()
        if any(x in k for x in exclude):
            continue
        if (any(n in k for n in names) or k in exact) and value and not _INVALID.search(value):
            return value.strip()
    return None


_INVALID = re.compile(r"^\s*(nicht zutreffend|does not apply|n/?a|unbekannt|keine angabe|-)\s*$", re.I)


# --------------------------------------------------------------------------- Produktart


KIND_RULES: dict[str, dict[str, Any]] = {
    "festplatte": {
        "category": re.compile(r"festplatte|laufwerke\s*&\s*speicher|hard\s*drive", re.I),
        "aspects": ("festplattenkapazität", "festplattenschnittstelle", "festplattentyp", "formfaktor"),
        "text": re.compile(r"\bhdd\b|\bsmart[-\s]?werte|crystaldiskinfo|betriebsstunden.*sektor", re.I),
    },
    "fahrzeug": {
        "category": re.compile(r"auto\s*&\s*motorrad:\s*fahrzeuge|\bautos\b|motorr[äa]der|wohnmobil|nutzfahrzeug", re.I),
        "aspects": ("kilometerstand", "erstzulassung", "kraftstoff"),
        "text": re.compile(r"\bkm[-\s]?stand\b|\berstzulassung\b|\bTÜV\s+(bis|neu)|\bHU\s+bis", re.I),
    },
    "haushaltsgeraet": {
        "category": re.compile(r"haushaltsger[äa]te|waschmaschine|trockner|geschirrsp[üu]l|k[üu]hl", re.I),
        "aspects": ("energieeffizienzklasse", "schleuderdrehzahl", "fassungsvermögen"),
        "text": re.compile(r"energieeffizienzklasse|schleuderdrehzahl", re.I),
    },
}


def detect_kinds(category_path: str, aspects: dict[str, str], text: str) -> list[str]:
    kinds: list[str] = []
    aspect_names = " ".join(aspects).lower()
    for kind, rule in KIND_RULES.items():
        if (rule["category"].search(category_path or "")
                or any(a in aspect_names for a in rule["aspects"])
                or rule["text"].search(text or "")):
            kinds.append(kind)
    return kinds


# --------------------------------------------------------------------------- allgemein


_MODEL_ASPECTS = ("herstellernummer", "mpn", "modellnummer")


def _general(title: str, text: str, aspects: dict[str, str]) -> list[Hint]:
    out: list[Hint] = []
    brand = _aspect(aspects, "marke", "brand", "hersteller", exclude=("nummer", "garantie"))
    if brand:
        out.append(Hint("brand", "Marke", brand, brand, "merkmale"))
    model = _aspect(aspects, "modell", "model", exclude=("nummer", "jahr", "number", "year"))
    if model:
        out.append(Hint("model", "Modell", model, model, "merkmale"))
    mpn = _aspect(aspects, *_MODEL_ASPECTS)
    if mpn and mpn != model:
        out.append(Hint("mpn", "Herstellernr.", mpn, mpn, "merkmale"))
    year = _aspect(aspects, "baujahr", "herstellungsjahr")
    if not year:
        m = re.search(r"\bbaujahr[:\s]*((?:19|20)\d{2})\b", text, re.I)
        year = m.group(1) if m else None
    if year:
        out.append(Hint("year", "Baujahr", year, year, "merkmale" if _aspect(aspects, "baujahr") else "beschreibung"))
    m = re.search(r"(\d{1,2})\s*(monate?|jahre?)\s*(?:restl?\.?\s*)?(?:herstellergarantie|garantie|gewährleistung)"
                  r"|(?:garantie|gewährleistung)\s*(?:bis|noch)\s*([\d./]{4,10})", text, re.I)
    if m:
        disp = f"{m.group(1)} {m.group(2)}" if m.group(1) else f"bis {m.group(3)}"
        out.append(Hint("warranty", "Garantie", disp, disp, "beschreibung"))
    if re.search(r"(mit|inkl\.?|original)\s*(kauf)?rechnung|rechnung\s*(vorhanden|liegt\s*bei|dabei)", text, re.I):
        out.append(Hint("invoice", "Rechnung", True, "vorhanden", "beschreibung"))
    if re.search(r"\bovp\b|originalverpackung|original\s*verpackt", f"{title}\n{text}", re.I):
        out.append(Hint("original_packaging", "OVP", True, "ja", "titel"))
    return out


# --------------------------------------------------------------------------- Festplatte

_HDD_PATTERNS: dict[str, tuple[str, list[re.Pattern[str]]]] = {
    "power_on_hours": ("Betriebsstunden", [
        re.compile(r"(?:betriebsstunden|betriebs-?std\.?|power[\s_-]*on[\s_-]*(?:hours?|time|count)|\bpoh\b)" + _GAP + _NUM, re.I),
        re.compile(r"(?:laufzeit|einschaltdauer|betriebsdauer)" + _GAP + _NUM + r"\s*(?:h\b|std|stunden)", re.I),
        re.compile(_NUM + r"\s*(?:betriebsstunden|betriebs-?std|power[\s-]*on[\s-]*hours)", re.I),
    ]),
    "power_cycles": ("Einschaltvorgänge", [
        re.compile(r"(?:einschaltvorg[äa]nge|einschaltzyklen|einschaltungen|power[\s_-]*cycles?(?:[\s_-]*count)?|start[\s/_-]*stop[\s_-]*count)" + _GAP + _NUM, re.I),
        re.compile(_NUM + r"\s*(?:einschaltvorg[äa]nge|einschaltungen|einschaltzyklen|power[\s-]*cycles)", re.I),
    ]),
    "reallocated_sectors": ("Reallocated", [
        re.compile(r"(?:reallocated[\s_-]*sectors?(?:[\s_-]*(?:count|ct))?|(?:wieder|neu)[\s-]*zugewiesene[n]?[\s]*sektoren|umgelagerte[\s]*sektoren)" + _GAP + _NUM, re.I),
    ]),
    "pending_sectors": ("Pending", [
        re.compile(r"(?:current[\s_-]*pending[\s_-]*sectors?(?:[\s_-]*count)?|pending[\s_-]*sectors?|schwebende[\s]*sektoren|ausstehende[\s]*sektoren)" + _GAP + _NUM, re.I),
    ]),
    "uncorrectable_sectors": ("Uncorrectable", [
        re.compile(r"(?:offline[\s_-]*uncorrectable(?:[\s_-]*sectors?)?(?:[\s_-]*count)?|uncorrectable[\s_-]*sectors?(?:[\s_-]*count)?|reported[\s_-]*uncorrect\w*|(?:nicht[\s]*korrigierbare|unkorrigierbare)[\s]*sektoren)" + _GAP + _NUM, re.I),
    ]),
}
_SECTOR_KEYS = {"reallocated_sectors", "pending_sectors", "uncorrectable_sectors"}
_ZERO_BAD_SECTORS = re.compile(
    r"(?:keine|0)\s+(?:defekte[n]?|fehlerhafte[n]?|schlechte[n]?|bad)\s*(?:sektoren|sectors|blocks?|bl[öo]cke)", re.I)
_BAD_SECTORS = re.compile(r"(?:defekte|fehlerhafte|bad)\s*(?:sektoren|sectors)" + _GAP + _NUM, re.I)

HDD_MODEL_RE = re.compile(
    r"\b("
    r"ST\d{3,5}[A-Z]{2}\d{3,4}[A-Z]?"                  # Seagate ST4000VN008
    r"|WD\d{2,3}[A-Z]{2,6}(?:-\d{2}[A-Z0-9]{5,6})?"    # WD WD40EFRX(-68N32N0)
    r"|WDB[A-Z0-9]{4,6}\d{4}[A-Z]{3}(?:-[A-Z0-9]{4})?" # WD extern
    r"|HU[SHCA]\d{3,6}[A-Z0-9]{2,8}"                    # HGST HUS726040ALE610
    r"|HD[NS]\d{6}[A-Z0-9]{4,6}"                        # HGST Deskstar
    r"|HDW[A-Z]\d{3}[A-Z0-9]{2,6}"                      # Toshiba HDWD140UZSVA
    r"|MG\d{2}[A-Z]{3}\d{3,4}[A-Z]?"                    # Toshiba MG04ACA400E
    r"|DT01ACA\d{3}|MD\d{2}ACA\d{3,4}[A-Z]?"            # Toshiba
    r"|HDT[A-Z]\d{3}[A-Z0-9]{2,6}"                      # Toshiba Canvio
    r"|STK[A-Z]\d{7}|STE[A-Z]\d{7}"                      # Seagate extern
    r")\b",
    re.IGNORECASE,
)


def detect_recording(text: str) -> str | None:
    cmr = bool(re.search(r"\bCMR\b|\bPMR\b|conventional\s+magnetic|perpendicular", text, re.I))
    smr = bool(re.search(r"\bSMR\b|shingled", text, re.I))
    if cmr and smr:
        return "unklar"
    return "CMR" if cmr else "SMR" if smr else None


def _hdd(title: str, text: str, aspects: dict[str, str]) -> list[Hint]:
    out: list[Hint] = []
    cap = detect_capacity(title) or detect_capacity(_aspect(aspects, "kapazität", "capacity") or "")
    if cap:
        out.append(Hint("capacity_tb", "Kapazität", cap, f"{cap:g} TB", "titel"))
    for key, (label, patterns) in _HDD_PATTERNS.items():
        raw = _find(patterns, text)
        if raw is None:
            continue
        n = _int(raw)
        unit = " h" if key == "power_on_hours" else ""
        flag = "bad" if key in _SECTOR_KEYS and n > 0 else None
        out.append(Hint(key, label, n, f"{_fmt_int(n)}{unit}", "beschreibung", flag))
    if _ZERO_BAD_SECTORS.search(text):
        out.append(Hint("bad_sectors", "Defekte Sektoren", 0, "0", "beschreibung"))
    else:
        m = _BAD_SECTORS.search(text)
        if m:
            n = _int(m.group(1))
            out.append(Hint("bad_sectors", "Defekte Sektoren", n, _fmt_int(n), "beschreibung", "bad" if n else None))
    model = None
    mpn = _aspect(aspects, *_MODEL_ASPECTS)
    if mpn:
        m = HDD_MODEL_RE.search(mpn)
        model = m.group(1).upper() if m else None
    if model is None:
        m = HDD_MODEL_RE.search(f"{title}\n{text}")
        model = m.group(1).upper() if m else None
    if model:
        out.append(Hint("model_number", "Modellnr.", model, model, "titel"))
    rec = detect_recording(f"{title}\n{text}")
    if rec:
        out.append(Hint("recording", "Aufzeichnung", rec, rec, "beschreibung", "warn" if rec == "SMR" else None))
    return out


# --------------------------------------------------------------------------- Fahrzeug


def _vehicle(title: str, text: str, aspects: dict[str, str]) -> list[Hint]:
    out: list[Hint] = []
    km = _aspect(aspects, "kilometerstand", "laufleistung")
    src = "merkmale"
    if not km:
        m = re.search(r"(?:km[-\s]?stand|laufleistung|kilometer(?:stand)?)" + _GAP + _NUM, text, re.I) \
            or re.search(_NUM + r"\s*km\b", f"{title}\n{text}", re.I)
        km, src = (m.group(1), "beschreibung") if m else (None, src)
    if km:
        digits = re.sub(r"[^\d]", "", km)
        n = int(digits) if digits else None
        out.append(Hint("mileage_km", "Kilometerstand", n if n is not None else km,
                        f"{_fmt_int(n)} km" if n is not None else km, src))
    ez = _aspect(aspects, "erstzulassung")
    if not ez:
        m = re.search(r"(?:\bEZ\b|erstzulassung)[:\s]*(\d{1,2}[./]\d{2,4}|\d{4})", text, re.I)
        ez = m.group(1) if m else None
    if ez:
        out.append(Hint("first_registration", "Erstzulassung", ez, ez, "merkmale"))
    m = re.search(r"(?:\bHU\b|\bTÜV\b)(?:\s*/\s*AU)?\s*(?:bis|neu\s*bis|:)?\s*(\d{1,2}[./]\d{2,4})", text, re.I)
    hu = _aspect(aspects, "hauptuntersuchung", exact=("hu", "hu bis", "hu/au", "tüv", "tüv bis"))         or (m.group(1) if m else None)
    if hu:
        out.append(Hint("inspection_until", "HU bis", hu, hu, "beschreibung"))
    power = _aspect(aspects, "leistung")
    if not power:
        m = re.search(r"(\d{2,3})\s*(PS|kW)\b", f"{title}\n{text}")
        power = f"{m.group(1)} {m.group(2)}" if m else None
    if power:
        out.append(Hint("power", "Leistung", power, power, "merkmale"))
    for key, label, names in (("fuel", "Kraftstoff", ("kraftstoff",)), ("transmission", "Getriebe", ("getriebe",)),
                              ("owners", "Vorbesitzer", ("vorbesitzer", "fahrzeughalter"))):
        v = _aspect(aspects, *names)
        if v:
            out.append(Hint(key, label, v, v, "merkmale"))
    if re.search(r"unfallfrei", text, re.I):
        out.append(Hint("accident_free", "Unfallfrei", True, "ja (laut Text)", "beschreibung"))
    elif re.search(r"unfall(schaden|wagen)|hagelschaden", text, re.I):
        out.append(Hint("accident_damage", "Schaden", True, "erwähnt", "beschreibung", "bad"))
    return out


# --------------------------------------------------------------------------- Haushaltsgerät


def _appliance(title: str, text: str, aspects: dict[str, str]) -> list[Hint]:
    out: list[Hint] = []
    eek = _aspect(aspects, "energieeffizienzklasse")
    if not eek:
        m = re.search(r"energie(?:effizienz)?(?:klasse)?[:\s]*([A-G]\+{0,3})(?![a-z])", text, re.I)
        eek = m.group(1).upper() if m else None
    if eek:
        out.append(Hint("energy_class", "Effizienz", eek, eek, "merkmale"))
    cap = _aspect(aspects, "fassungsvermögen", "beladungsmenge", "kapazität")
    if not cap:
        m = re.search(r"(\d{1,2}(?:[.,]\d)?)\s*kg\b", f"{title}\n{text}", re.I)
        cap = f"{m.group(1)} kg" if m else None
    if cap:
        out.append(Hint("capacity", "Fassungsvermögen", cap, cap, "merkmale"))
    rpm = _aspect(aspects, "schleuderdrehzahl", "drehzahl")
    if not rpm:
        m = re.search(r"(\d{3,4})\s*(?:U/?min|upm|touren)", f"{title}\n{text}", re.I)
        rpm = f"{m.group(1)} U/min" if m else None
    if rpm:
        out.append(Hint("spin_rpm", "Schleudern", rpm, rpm, "merkmale"))
    return out


EXTRACTORS: dict[str, Callable[[str, str, dict[str, str]], list[Hint]]] = {
    "festplatte": _hdd,
    "fahrzeug": _vehicle,
    "haushaltsgeraet": _appliance,
}


def extract_hints(title: str, description: str, aspects: dict[str, str], *, category_path: str = "",
                  extra_text: str = "", force_kinds: list[str] | None = None) -> dict[str, Any]:
    aspect_text = "\n".join(f"{k}: {v}" for k, v in aspects.items())
    text = "\n".join(t for t in (description, aspect_text, extra_text) if t)
    kinds = list(dict.fromkeys((force_kinds or []) + detect_kinds(category_path, aspects, f"{title}\n{text}")))
    fields: list[Hint] = []
    for kind in kinds:
        fields += EXTRACTORS[kind](title, text, aspects)
    general = _general(title, text, aspects)
    # Duplikate (gleicher key) vermeiden – produktspezifische Werte zuerst
    keys = {f.key for f in fields}
    fields += [g for g in general if g.key not in keys]
    return {"kinds": kinds, "fields": [asdict(f) for f in fields]}


def hint_value(hints: dict[str, Any], key: str) -> Any:
    for f in hints.get("fields", []):
        if f.get("key") == key:
            return f.get("value")
    return None
