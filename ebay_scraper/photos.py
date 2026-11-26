"""Foto-Fingerabdrücke (dHash) gegen geklaute Bilder.

Für jedes geladene **Foto** wird ein 256-Bit-Differenz-Hash berechnet. Taucht (fast) dasselbe Foto in einem
Angebot eines **anderen Verkäufers** auf – heute oder in den letzten Wochen –, ist das ein starkes Indiz
für ein Fake-Angebot mit fremden Bildern.

„Flache“ Bilder (Screenshots, Freisteller auf Weiß, Herstellerbilder) werden bewusst **nicht** verglichen:
Zwei verschiedene CrystalDiskInfo-Screenshots haben praktisch denselben Hash (gleiches Layout), und
Stockfotos sind bei Händlern normal. Gemessen wird das über den Anteil der Pixel in der häufigsten
Helligkeitsstufe.

Nur Pillow, keine zusätzlichen Pakete.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from PIL import Image

from .jsonio import read_json, write_json

HASH_SIZE = 16          # 16×16 = 256 Bit
MAX_DISTANCE = 10       # Bits Unterschied, bis zu denen zwei Fotos als „gleich“ gelten (~4 %)
FLAT_LIMIT = 0.45       # mehr als 45 % der Pixel in einer Helligkeitsstufe = flaches Bild -> nicht vergleichen
KEEP_DAYS = 60


def _dhash_gray(gray: Image.Image) -> int:
    n = HASH_SIZE
    px = gray.resize((n + 1, n), Image.Resampling.BILINEAR).tobytes()
    bits = 0
    for row in range(n):
        base = row * (n + 1)
        for col in range(n):
            bits = (bits << 1) | (1 if px[base + col] > px[base + col + 1] else 0)
    return bits


def flatness(gray: Image.Image) -> float:
    """Anteil der Pixel in der häufigsten von 16 Helligkeitsstufen (0..1)."""
    px = gray.resize((64, 64), Image.Resampling.BILINEAR).tobytes()
    bins = [0] * 16
    for v in px:
        bins[v >> 4] += 1
    return max(bins) / len(px)


def dhash(path: Path) -> int:
    """256-Bit-Differenz-Hash (Graustufen 17×16, jedes Pixel mit dem rechten Nachbarn verglichen)."""
    with Image.open(path) as img:
        return _dhash_gray(img.convert("L"))


def photo_hash(path: Path) -> int | None:
    """Hash nur für echte Fotos; flache Bilder (Screenshots, Freisteller) -> None."""
    with Image.open(path) as img:
        gray = img.convert("L")
        if flatness(gray) > FLAT_LIMIT:
            return None
        return _dhash_gray(gray)


def informative(h: int) -> bool:
    """Fast einfarbige Bilder (fast nur 0- oder 1-Bits) nicht vergleichen – die matchen alles."""
    ones = h.bit_count()
    total = HASH_SIZE * HASH_SIZE
    return total * 0.06 <= ones <= total * 0.94


@dataclass
class PhotoMatch:
    legacy_item_id: str
    seller: str | None
    date: str
    image: str
    distance: int

    def to_dict(self) -> dict[str, Any]:
        return {"legacy_item_id": self.legacy_item_id, "seller": self.seller, "date": self.date,
                "image": self.image, "distance": self.distance}


class PhotoIndex:
    """Gespeichert in state/photo_hashes.json als Liste [hash_hex, lid, seller, date, image]."""

    def __init__(self, path: Path):
        self.path = path
        data = read_json(path, default={}) or {}
        self.entries: list[tuple[int, str, str | None, str, str]] = []
        for e in data.get("entries", []) if isinstance(data, dict) else []:
            try:
                if len(e[0]) == HASH_SIZE * HASH_SIZE // 4:  # alte Hashgrößen ignorieren
                    self.entries.append((int(e[0], 16), str(e[1]), e[2], str(e[3]), str(e[4])))
            except (ValueError, IndexError, TypeError):
                continue

    def find(self, h: int, *, legacy_item_id: str, seller: str | None) -> list[PhotoMatch]:
        """Gleiche Fotos in **anderen** Angeboten **anderer** Verkäufer."""
        if not informative(h):
            return []
        out: list[PhotoMatch] = []
        for eh, lid, eseller, day, image in self.entries:
            if lid == legacy_item_id or (seller and eseller == seller):
                continue
            dist = (eh ^ h).bit_count()
            if dist <= MAX_DISTANCE:
                out.append(PhotoMatch(lid, eseller, day, image, dist))
        return out

    def add(self, h: int, *, legacy_item_id: str, seller: str | None, day: str, image: str) -> None:
        if not informative(h):
            return
        key = (h, legacy_item_id, image)
        if any((e[0], e[1], e[4]) == key for e in self.entries[-500:]):
            return
        self.entries.append((h, legacy_item_id, seller, day, image))

    def prune(self, today: date, keep_days: int = KEEP_DAYS) -> None:
        cutoff = (today - timedelta(days=keep_days)).isoformat()
        self.entries = [e for e in self.entries if e[3] >= cutoff]

    def save(self) -> None:
        write_json(self.path, {"version": 1,
                               "entries": [[f"{h:0{HASH_SIZE * HASH_SIZE // 4}x}", lid, s, d, i]
                                           for h, lid, s, d, i in self.entries]})


def check_items(items: list[dict[str, Any]], item_dirs: dict[str, Path], index: PhotoIndex, day: str
                ) -> dict[str, list[dict[str, Any]]]:
    """Hasht alle Bilder der Kandidaten, sucht Dubletten (Verlauf + aktueller Lauf), trägt sie ein.

    Gibt legacy_item_id -> Liste der Treffer zurück (je fremdem Angebot nur der beste Treffer).
    """
    hashes: dict[str, list[tuple[int, str]]] = {}
    for item in items:
        lid = item["legacy_item_id"]
        for name in item.get("images") or []:
            try:
                h = photo_hash(item_dirs[lid] / name)
            except (OSError, KeyError):
                continue
            if h is not None:
                hashes.setdefault(lid, []).append((h, name))
    # erst alle des aktuellen Laufs eintragen, damit auch Dubletten innerhalb eines Tages auffallen
    sellers = {i["legacy_item_id"]: (i.get("seller") or {}).get("username") for i in items}
    for lid, hs in hashes.items():
        for h, name in hs:
            index.add(h, legacy_item_id=lid, seller=sellers.get(lid), day=day, image=name)
    result: dict[str, list[dict[str, Any]]] = {}
    for lid, hs in hashes.items():
        best: dict[str, PhotoMatch] = {}
        for h, _ in hs:
            for m in index.find(h, legacy_item_id=lid, seller=sellers.get(lid)):
                if m.legacy_item_id not in best or m.distance < best[m.legacy_item_id].distance:
                    best[m.legacy_item_id] = m
        if best:
            result[lid] = [m.to_dict() for m in sorted(best.values(), key=lambda m: (m.distance, m.date))]
    return result
