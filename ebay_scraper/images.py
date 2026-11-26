"""Bilder laden (nur i.ebayimg.com), verkleinern auf max. 1600 px, EXIF entfernen."""

from __future__ import annotations

import io
import logging
from pathlib import Path
from typing import Callable

import requests
from PIL import Image, ImageOps

from .details import is_ebay_image

log = logging.getLogger(__name__)

MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
ImageFetcher = Callable[[str], bytes]


class ImageError(Exception):
    pass


def http_fetcher(timeout: float = 20.0) -> ImageFetcher:
    session = requests.Session()
    session.headers["User-Agent"] = "ebay_scraper/0.1 (+image download)"

    def fetch(url: str) -> bytes:
        if not is_ebay_image(url):
            raise ImageError(f"Nicht erlaubter Bild-Host: {url}")
        with session.get(url, timeout=timeout, stream=True) as resp:
            if resp.status_code != 200:
                raise ImageError(f"HTTP {resp.status_code}")
            chunks: list[bytes] = []
            size = 0
            for chunk in resp.iter_content(64 * 1024):
                size += len(chunk)
                if size > MAX_DOWNLOAD_BYTES:
                    raise ImageError("Bild zu groß")
                chunks.append(chunk)
            return b"".join(chunks)

    return fetch


def process_image(data: bytes, *, max_side: int, quality: int) -> bytes:
    """Dreht nach EXIF, verkleinert (nie vergrößert), speichert als JPEG ohne Metadaten."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode in ("RGBA", "LA", "P"):
                img = img.convert("RGBA")
                bg = Image.new("RGB", img.size, (255, 255, 255))
                bg.paste(img, mask=img.split()[-1])
                img = bg
            elif img.mode != "RGB":
                img = img.convert("RGB")
            if max(img.size) > max_side:
                img.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            # ohne exif=/icc_profile= -> keine Metadaten im Ergebnis
            img.save(out, "JPEG", quality=quality, optimize=True, progressive=True)
            return out.getvalue()
    except (OSError, Image.DecompressionBombError) as exc:
        raise ImageError(f"Bild nicht lesbar: {exc}") from exc


def download_images(
    urls: list[tuple[str, str]],
    dest_dir: Path,
    fetch: ImageFetcher,
    *,
    max_side: int,
    quality: int,
) -> list[str]:
    """Lädt (große URL, Fallback-URL)-Paare nach dest_dir/img_01.jpg … Fehler werden geloggt."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    names: list[str] = []
    for big, original in urls:
        data: bytes | None = None
        for url in dict.fromkeys((big, original)):
            try:
                data = fetch(url)
                break
            except (ImageError, requests.RequestException) as exc:
                log.debug("Bild %s fehlgeschlagen: %s", url, exc)
        if data is None:
            log.warning("Bild konnte nicht geladen werden: %s", original)
            continue
        try:
            jpeg = process_image(data, max_side=max_side, quality=quality)
        except ImageError as exc:
            log.warning("%s (%s)", exc, original)
            continue
        name = f"img_{len(names) + 1:02d}.jpg"
        (dest_dir / name).write_bytes(jpeg)
        names.append(name)
    return names
