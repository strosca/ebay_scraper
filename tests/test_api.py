from __future__ import annotations

from typing import Any

import pytest
import requests

from ebay_scraper.api import AuthError, BudgetExceeded, EbayApiError, EbayClient, NotFound
from ebay_scraper.config import Config, Credentials

CREDS = Credentials("my-client-id", "my-secret")


class FakeResponse:
    def __init__(self, status: int, payload: Any = None, headers: dict[str, str] | None = None):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}
        self.text = str(payload)

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeSession:
    def __init__(self, responses: list[Any]):
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append({"method": method, "url": url, **kwargs})
        nxt = self.responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def token_ok(tok: str = "TOKEN1") -> FakeResponse:
    return FakeResponse(200, {"access_token": tok, "expires_in": 7200, "token_type": "Application Access Token"})


def make_client(config: Config, responses: list[Any]) -> tuple[EbayClient, FakeSession, list[float]]:
    session = FakeSession(responses)
    sleeps: list[float] = []
    client = EbayClient(config, CREDS, session=session, sleep=sleeps.append, clock=lambda: 1_000_000.0)
    return client, session, sleeps


def test_token_request_and_headers(config: Config) -> None:
    client, session, _ = make_client(config, [token_ok(), FakeResponse(200, {"total": 1})])
    assert client.search({"q": "4TB"}) == {"total": 1}

    token_call, search_call = session.calls
    assert token_call["method"] == "POST"
    assert token_call["url"].endswith("/identity/v1/oauth2/token")
    assert token_call["data"]["grant_type"] == "client_credentials"
    assert token_call["data"]["scope"] == "https://api.ebay.com/oauth/api_scope"
    assert token_call["headers"]["Authorization"].startswith("Basic ")
    assert token_call["timeout"] == config.api.timeout_seconds

    h = search_call["headers"]
    assert h["Authorization"] == "Bearer TOKEN1"
    assert h["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_DE"
    assert h["Accept-Language"] == "de-DE"
    assert h["X-EBAY-C-ENDUSERCTX"] == "contextualLocation=country%3DDE%2Czip%3D00000"
    assert client.calls_this_run == 1


def test_token_is_cached_on_disk(config: Config) -> None:
    client, _, _ = make_client(config, [token_ok(), FakeResponse(200, {})])
    client.search({"q": "x"})
    # neuer Client (z. B. nächster Cron-Lauf) nutzt den Cache -> kein Token-Request
    client2, session2, _ = make_client(config, [FakeResponse(200, {})])
    client2.search({"q": "x"})
    assert len(session2.calls) == 1
    assert not client2.last_token_was_fresh
    assert client2.usage.get()["token_requests"] == 1


def test_secret_not_in_token_cache(config: Config) -> None:
    client, _, _ = make_client(config, [token_ok()])
    client.get_token()
    text = (config.cache_dir / "token.json").read_text(encoding="utf-8")
    assert "my-secret" not in text and "my-client-id" not in text


def test_retry_on_429_and_5xx(config: Config) -> None:
    client, session, sleeps = make_client(
        config,
        [
            token_ok(),
            FakeResponse(429, {}, headers={"Retry-After": "3"}),
            FakeResponse(503, {}),
            requests.Timeout("slow"),
            FakeResponse(200, {"ok": True}),
        ],
    )
    assert client.search({}) == {"ok": True}
    assert len(sleeps) == 3
    assert sleeps[0] == 3.0  # Retry-After respektiert
    assert client.calls_this_run == 4  # jeder Versuch zählt


def test_gives_up_after_max_retries(config: Config) -> None:
    n = config.api.max_retries + 1
    client, _, _ = make_client(config, [token_ok()] + [FakeResponse(500, {})] * n)
    with pytest.raises(EbayApiError, match="nach 5 Versuchen"):
        client.search({})


def test_401_refreshes_token_once(config: Config) -> None:
    client, session, _ = make_client(
        config, [token_ok("OLD"), FakeResponse(401, {}), token_ok("NEW"), FakeResponse(200, {"a": 1})]
    )
    assert client.search({}) == {"a": 1}
    assert session.calls[-1]["headers"]["Authorization"] == "Bearer NEW"


def test_invalid_client_message(config: Config) -> None:
    client, _, _ = make_client(config, [FakeResponse(401, {"error": "invalid_client", "error_description": "x"})])
    with pytest.raises(AuthError, match="invalid_client"):
        client.get_token()


def test_404_raises_not_found(config: Config) -> None:
    client, _, _ = make_client(
        config, [token_ok(), FakeResponse(404, {"errors": [{"errorId": 11001, "message": "gone"}]})]
    )
    with pytest.raises(NotFound):
        client.get_item("v1|123|0")


def test_item_id_is_url_encoded(config: Config) -> None:
    client, session, _ = make_client(config, [token_ok(), FakeResponse(200, {})])
    client.get_item("v1|123|0")
    assert session.calls[-1]["url"].endswith("/buy/browse/v1/item/v1%7C123%7C0")


def test_daily_budget_enforced(config: Config) -> None:
    client, session, _ = make_client(config, [token_ok()])
    allowed = config.api.daily_call_limit - config.api.daily_call_reserve
    client.usage.add("api_calls", allowed)
    with pytest.raises(BudgetExceeded):
        client.search({})
    assert all("item_summary" not in c["url"] for c in session.calls)
