"""Optionale Push-Nachrichten über ntfy (https://ntfy.sh oder selbst gehostet).

Aus, solange ``notify.ntfy_url`` in config.yaml leer ist. Es wird JSON gesendet (UTF-8-sicher für Umlaute/€).
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlsplit

import requests

from .config import Config

log = logging.getLogger(__name__)
PRIORITY = {"low": 2, "default": 3, "high": 4, "urgent": 5}


def send(config: Config, title: str, message: str, *, priority: str = "default",
         tags: list[str] | None = None, click: str | None = None,
         post: Any = requests.post) -> bool:
    url = config.notify.ntfy_url
    if not url:
        return False
    parts = urlsplit(url)
    topic = parts.path.strip("/")
    if not parts.scheme or not parts.netloc or not topic or "/" in topic:
        log.warning("notify.ntfy_url ungültig (erwartet z. B. https://ntfy.sh/mein-topic)")
        return False
    payload: dict[str, Any] = {"topic": topic, "title": title[:200], "message": message[:4000],
                               "priority": PRIORITY.get(priority, 3), "tags": tags or []}
    if click:
        payload["click"] = click
    try:
        resp = post(f"{parts.scheme}://{parts.netloc}/", json=payload, timeout=10)
        if resp.status_code >= 300:
            log.warning("ntfy antwortet %s", resp.status_code)
            return False
        return True
    except requests.RequestException as exc:
        log.warning("Push-Nachricht fehlgeschlagen: %s", exc)
        return False
