"""Client für die eBay Browse API (OAuth Client-Credentials, Retry, Call-Zähler)."""

from __future__ import annotations

import base64
import hashlib
import logging
import random
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import requests

from .config import Config, Credentials
from .jsonio import read_json, write_json

log = logging.getLogger(__name__)

TOKEN_PATH = "/identity/v1/oauth2/token"
SEARCH_PATH = "/buy/browse/v1/item_summary/search"
ITEM_PATH = "/buy/browse/v1/item/{item_id}"
TREE_ID_PATH = "/commerce/taxonomy/v1/get_default_category_tree_id"
SUGGEST_PATH = "/commerce/taxonomy/v1/category_tree/{tree_id}/get_category_suggestions"
SCOPE = "https://api.ebay.com/oauth/api_scope"
TOKEN_SAFETY_SECONDS = 300  # Token 5 min vor Ablauf erneuern
MAX_BACKOFF_SECONDS = 60.0


class EbayApiError(Exception):
    """Fehler bei einem eBay-Aufruf. ``str(exc)`` ist für Menschen lesbar."""

    def __init__(self, message: str, *, status: int | None = None, error_id: str | int | None = None):
        super().__init__(message)
        self.status = status
        self.error_id = error_id


class AuthError(EbayApiError):
    """Token konnte nicht geholt werden (falsche Keys, falsche Umgebung …)."""


class BudgetExceeded(EbayApiError):
    """Tageslimit für API-Calls bzw. Token-Anfragen (abzgl. Reserve) erreicht."""


class NotFound(EbayApiError):
    """Artikel existiert nicht (mehr)."""


# --------------------------------------------------------------------------- Zähler


class UsageCounter:
    """Zählt API-Calls und Token-Anfragen pro Tag in .cache/api_usage.json."""

    def __init__(self, path: Path, today: Callable[[], date] = date.today):
        self.path = path
        self._today = today

    def _load(self) -> dict[str, Any]:
        data = read_json(self.path, default={}) or {}
        key = self._today().isoformat()
        if data.get("date") != key:
            data = {"date": key, "api_calls": 0, "token_requests": 0}
        return data

    def get(self) -> dict[str, Any]:
        return self._load()

    def add(self, field_name: str, n: int = 1) -> int:
        data = self._load()
        data[field_name] = int(data.get(field_name, 0)) + n
        write_json(self.path, data)
        return data[field_name]


# --------------------------------------------------------------------------- Token


@dataclass
class Token:
    access_token: str
    expires_at: float

    def valid(self, now: float) -> bool:
        return bool(self.access_token) and now < self.expires_at - TOKEN_SAFETY_SECONDS


def _cache_key(creds: Credentials, environment: str) -> str:
    """Hash, damit ein Wechsel von Keys/Umgebung den Cache ungültig macht (ohne Klartext)."""
    return hashlib.sha256(f"{environment}:{creds.client_id}".encode()).hexdigest()[:16]


# --------------------------------------------------------------------------- Client


class EbayClient:
    def __init__(
        self,
        config: Config,
        credentials: Credentials,
        *,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ):
        self.config = config
        self.settings = config.api
        self._creds = credentials
        self._session = session or requests.Session()
        self._sleep = sleep
        self._clock = clock
        self._token: Token | None = None
        self._token_path = config.cache_dir / "token.json"
        self._cache_key = _cache_key(credentials, self.settings.environment)
        self.usage = UsageCounter(config.cache_dir / "api_usage.json")
        self.calls_this_run = 0
        self.last_token_was_fresh = False

    # ----------------------------------------------------------------- Token

    def _load_cached_token(self) -> Token | None:
        data = read_json(self._token_path)
        if not isinstance(data, dict) or data.get("key") != self._cache_key:
            return None
        token = Token(str(data.get("access_token", "")), float(data.get("expires_at", 0)))
        return token if token.valid(self._clock()) else None

    def get_token(self, *, force_refresh: bool = False) -> Token:
        now = self._clock()
        if not force_refresh:
            if self._token and self._token.valid(now):
                return self._token
            cached = self._load_cached_token()
            if cached:
                log.debug("Token aus Cache verwendet (gültig bis %s)", time.ctime(cached.expires_at))
                self._token = cached
                self.last_token_was_fresh = False
                return cached
        self._token = self._request_token()
        self.last_token_was_fresh = True
        return self._token

    def _request_token(self) -> Token:
        used = int(self.usage.get().get("token_requests", 0))
        if used >= self.settings.daily_token_limit:
            raise BudgetExceeded(
                f"Tageslimit für Token-Anfragen erreicht ({used}/{self.settings.daily_token_limit})."
            )
        basic = base64.b64encode(
            f"{self._creds.client_id}:{self._creds.client_secret}".encode()
        ).decode("ascii")
        headers = {
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        body = {"grant_type": "client_credentials", "scope": SCOPE}
        log.info("Hole neues Application Access Token (%s)", self.settings.environment)
        resp = self._send("POST", self.settings.base_url + TOKEN_PATH, headers=headers, data=body,
                          counter="token_requests")
        if resp.status_code != 200:
            raise AuthError(_describe_token_error(resp, self.settings.environment), status=resp.status_code)
        try:
            payload = resp.json()
            access_token = str(payload["access_token"])
            expires_in = float(payload.get("expires_in", 7200))
        except (ValueError, KeyError) as exc:
            raise AuthError("Unerwartete Antwort vom Token-Endpunkt.") from exc
        token = Token(access_token, self._clock() + expires_in)
        write_json(
            self._token_path,
            {"key": self._cache_key, "access_token": token.access_token, "expires_at": token.expires_at},
            private=True,
        )
        return token

    # ----------------------------------------------------------------- HTTP

    def _api_headers(self, token: str) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {token}",
            "X-EBAY-C-MARKETPLACE-ID": self.settings.marketplace_id,
            "Accept-Language": self.settings.accept_language,
            "Accept": "application/json",
        }
        if self.config.zip_code:
            ctx = quote(f"country={self.config.country},zip={self.config.zip_code}", safe="")
            headers["X-EBAY-C-ENDUSERCTX"] = f"contextualLocation={ctx}"
        return headers

    def _check_budget(self) -> None:
        used = int(self.usage.get().get("api_calls", 0))
        allowed = self.settings.daily_call_limit - self.settings.daily_call_reserve
        if used >= allowed:
            raise BudgetExceeded(
                f"API-Tagesbudget erreicht: {used} Calls heute, erlaubt {allowed} "
                f"(Limit {self.settings.daily_call_limit} − Reserve {self.settings.daily_call_reserve})."
            )

    def _backoff(self, attempt: int, resp: requests.Response | None) -> float:
        if resp is not None:
            retry_after = resp.headers.get("Retry-After")
            if retry_after:
                try:
                    return min(float(retry_after), MAX_BACKOFF_SECONDS)
                except ValueError:
                    pass
        base = self.settings.backoff_base_seconds * (2 ** attempt)
        return min(base + random.uniform(0, base / 2), MAX_BACKOFF_SECONDS)

    def _send(self, method: str, url: str, *, counter: str, **kwargs: Any) -> requests.Response:
        """HTTP mit Timeout + Retry bei 429/5xx/Netzwerkfehlern. Jeder Versuch zählt."""
        attempts = self.settings.max_retries + 1
        last_error: str = ""
        for attempt in range(attempts):
            if counter == "api_calls":
                self._check_budget()
            self.usage.add(counter)
            if counter == "api_calls":
                self.calls_this_run += 1
            resp: requests.Response | None = None
            try:
                resp = self._session.request(method, url, timeout=self.settings.timeout_seconds, **kwargs)
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                log.warning("Netzwerkfehler (%s), Versuch %d/%d", type(exc).__name__, attempt + 1, attempts)
            else:
                if resp.status_code == 429 or resp.status_code >= 500:
                    last_error = f"HTTP {resp.status_code}"
                    log.warning("eBay antwortet %s, Versuch %d/%d", resp.status_code, attempt + 1, attempts)
                else:
                    return resp
            if attempt + 1 < attempts:
                wait = self._backoff(attempt, resp)
                log.info("Warte %.1f s vor erneutem Versuch", wait)
                self._sleep(wait)
        raise EbayApiError(f"eBay nicht erreichbar nach {attempts} Versuchen ({last_error}).")

    def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """GET auf die Browse API. Bei 401 wird das Token einmal erneuert."""
        url = self.settings.base_url + path
        for refreshed in (False, True):
            token = self.get_token(force_refresh=refreshed)
            resp = self._send("GET", url, params=params, headers=self._api_headers(token.access_token),
                              counter="api_calls")
            if resp.status_code == 401 and not refreshed:
                log.info("Token abgelehnt (401) – hole neues Token")
                continue
            break
        if resp.status_code == 200:
            try:
                return resp.json()
            except ValueError as exc:
                raise EbayApiError("eBay hat kein gültiges JSON geliefert.", status=200) from exc
        if resp.status_code == 204:
            return {}
        message, error_id = _parse_api_error(resp)
        if resp.status_code == 404:
            raise NotFound(message, status=404, error_id=error_id)
        raise EbayApiError(message, status=resp.status_code, error_id=error_id)

    # ----------------------------------------------------------------- Endpunkte

    def search(self, params: dict[str, Any]) -> dict[str, Any]:
        """item_summary/search – ``params`` direkt laut eBay-Doku (q, category_ids, filter …)."""
        return self.get(SEARCH_PATH, params=params)

    def get_item(self, item_id: str) -> dict[str, Any]:
        """getItem mit RESTful-ID (``v1|123456789|0``)."""
        return self.get(ITEM_PATH.format(item_id=quote(item_id, safe="")))

    def category_tree_id(self) -> str:
        """Kategoriebaum des Marktplatzes (EBAY_DE = 77), lokal gecacht."""
        path = self.config.cache_dir / "category_tree.json"
        cached = read_json(path) or {}
        if cached.get("marketplace") == self.settings.marketplace_id and cached.get("id"):
            return str(cached["id"])
        data = self.get(TREE_ID_PATH, params={"marketplace_id": self.settings.marketplace_id})
        tree_id = str(data.get("categoryTreeId") or "")
        if not tree_id:
            raise EbayApiError("eBay hat keine Kategoriebaum-ID geliefert.")
        write_json(path, {"marketplace": self.settings.marketplace_id, "id": tree_id})
        return tree_id

    def category_suggestions(self, query: str) -> list[dict[str, str]]:
        """Passende Kategorien zu einem Suchbegriff: ``[{id, name, path}]`` (Taxonomy API)."""
        data = self.get(SUGGEST_PATH.format(tree_id=self.category_tree_id()), params={"q": query})
        return parse_category_suggestions(data)


def parse_category_suggestions(data: dict[str, Any]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for s in data.get("categorySuggestions") or []:
        cat = s.get("category") or {}
        ancestors = [a.get("categoryName", "") for a in reversed(s.get("categoryTreeNodeAncestors") or [])]
        ancestors = [a for a in ancestors if a and a.lower() != "root"]
        if cat.get("categoryId"):
            out.append({"id": str(cat["categoryId"]), "name": str(cat.get("categoryName", "")),
                        "path": " › ".join(ancestors)})
    return out


# --------------------------------------------------------------------------- Fehlertexte


def _parse_api_error(resp: requests.Response) -> tuple[str, str | int | None]:
    try:
        errors = resp.json().get("errors") or []
    except ValueError:
        errors = []
    if errors:
        first = errors[0]
        text = first.get("longMessage") or first.get("message") or "unbekannter Fehler"
        return f"eBay-Fehler {resp.status_code} (errorId {first.get('errorId')}): {text}", first.get("errorId")
    return f"eBay-Fehler {resp.status_code}: {resp.text[:300]}", None


def _describe_token_error(resp: requests.Response, environment: str) -> str:
    try:
        payload = resp.json()
    except ValueError:
        payload = {}
    code = payload.get("error", "")
    desc = payload.get("error_description", "")
    if code == "invalid_client":
        return (
            "eBay lehnt die Zugangsdaten ab (invalid_client). Prüfe EBAY_CLIENT_ID und "
            f"EBAY_CLIENT_SECRET in .env – und ob es das {environment.capitalize()}-Keyset ist "
            "(Sandbox-Keys funktionieren nicht gegen Production und umgekehrt)."
        )
    if code == "invalid_scope":
        return "eBay lehnt den Scope ab (invalid_scope). Ist das Keyset für die Buy-APIs freigeschaltet?"
    if code:
        return f"Token-Anfrage fehlgeschlagen: {code} – {desc}"
    return f"Token-Anfrage fehlgeschlagen (HTTP {resp.status_code})."
