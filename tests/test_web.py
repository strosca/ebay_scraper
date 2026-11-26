from __future__ import annotations

import base64
from datetime import date
from urllib.parse import parse_qs, quote

import pytest

from ebay_scraper.config import Config
from ebay_scraper.fetch import run_fetch
from ebay_scraper.mock import MockEbayClient, mock_image_fetcher, simulate_ai
from ebay_scraper.tasks import TaskError, load_tasks, save_tasks, spec_from_dict
from ebay_scraper.web import Request, WebApp, ends_text, eur


@pytest.fixture
def app(config: Config) -> WebApp:
    from ebay_scraper.mock import DEMO_EXTRA_TASKS

    tasks = load_tasks(config) + [spec_from_dict(t) for t in DEMO_EXTRA_TASKS]
    save_tasks(config, tasks)
    run_fetch(config, MockEbayClient(), tasks, day=date(2026, 11, 24), fetch_image=mock_image_fetcher)
    simulate_ai(config.root, "2026-11-24")
    run_fetch(config, MockEbayClient(), tasks, day=date(2026, 11, 25), fetch_image=mock_image_fetcher)
    return WebApp(config, demo=True, client_factory=MockEbayClient)


def get(app: WebApp, path: str, **headers: str) -> tuple[int, str, dict[str, str]]:
    path, _, qs = path.partition("?")
    resp = app.handle(Request("GET", path, parse_qs(qs), {}, headers))
    return resp.status, resp.body.decode("utf-8", "replace"), resp.headers


def post(app: WebApp, path: str, form: str, **headers: str) -> tuple[int, str, dict[str, str]]:
    resp = app.handle(Request("POST", path, {}, parse_qs(form, keep_blank_values=True), headers))
    return resp.status, resp.body.decode("utf-8", "replace"), resp.headers


def test_pages_render(app: WebApp) -> None:
    for path in ("/", "/?tab=inbox", "/?tab=rejected", "/?tab=gems&sort=price", "/tasks", "/tasks/new",
                 "/tasks/intern_4tb/edit", "/tasks/intern_4tb/preview", "/status"):
        status, body, _ = get(app, path)
        assert status == 200, path
        assert 'name="viewport"' in body


def test_offers_link_to_ebay(app: WebApp) -> None:
    _, body, _ = get(app, "/")
    assert "https://www.ebay.de/itm/" in body and 'target="_blank"' in body and "noopener" in body
    assert "Empfehlungen" in body and "eBay-<b>Radar</b>" in body and "HDD-Radar" not in body


def test_all_view_groups_by_task_with_ranking(app: WebApp) -> None:
    _, body, _ = get(app, "/")
    assert body.count('class="ghead"') >= 2 and "Top " in body
    assert "€/TB" in body  # Preis je Einheit beim Profil Festplatten
    assert 'class="k">Betriebsstunden' in body  # Eigenschafts-Chip der (Demo-)KI


def test_category_api(app: WebApp) -> None:
    import json as _json

    status, body, headers = get(app, "/api/categories?q=waschmaschine")
    data = _json.loads(body)
    assert status == 200 and headers["Content-Type"].startswith("application/json")
    assert data["items"][0]["id"] == "71256"
    assert _json.loads(get(app, "/api/categories?q=x")[1]) == {"items": []}


def test_category_api_without_keys(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    import json as _json

    monkeypatch.delenv("EBAY_CLIENT_ID", raising=False)
    monkeypatch.delenv("EBAY_CLIENT_SECRET", raising=False)
    data = _json.loads(get(WebApp(config), "/api/categories?q=waschmaschine")[1])
    assert "API-Schlüssel" in data["error"]


def test_expired_task_marked(app: WebApp, config: Config) -> None:
    post(app, "/tasks/save", "label=Alt&queries=x&buying_options=FIXED_PRICE&conditions=new&ends_on=2020-01-01")
    _, body, _ = get(app, "/tasks")
    assert "abgelaufen am 01.01.2020" in body


def test_task_filter(app: WebApp) -> None:
    _, body, _ = get(app, "/?tab=inbox&task=extern_8tb")
    assert "8TB" in body and "WD Red Plus 4TB" not in body


def test_image_route_and_traversal(app: WebApp) -> None:
    _, body, _ = get(app, "/?tab=inbox")
    src = body.split('src="/img/inbox/')[1].split('"')[0]
    status, _, headers = get(app, f"/img/inbox/{src}")
    assert status == 200 and headers["Content-Type"] == "image/jpeg"
    for bad in ("/img/inbox/../../config.yaml", "/img/state/x/y/seen.json", "/img/inbox/a/b/item.json"):
        assert get(app, bad)[0] == 404


def test_create_edit_toggle_delete_task(app: WebApp, config: Config) -> None:
    form = ("original_id=&label=Mein+Test&queries=4tb+hdd+sata%0A4+tb+festplatte"
            "&category_ids=56083&category_names=Interne+Festplatten&category_custom=131553&profile=festplatten"
            "&price_min_eur=30&price_max_eur=70&buying_options=FIXED_PRICE&auction_ends_within_hours=24"
            "&conditions=used&ends_on=2027-01-31&max_results=50&detail_candidates=5&enabled=1"
            "&require_known_brand=1&extra_excludes=Green,+Laptop&notes=nur+CMR")
    status, _, headers = post(app, "/tasks/save", form)
    assert status == 303 and headers["Location"] == "/tasks?msg=saved"
    spec = next(t for t in load_tasks(config) if t.label == "Mein Test")
    assert spec.id == "mein_test" and spec.queries == ["4tb hdd sata", "4 tb festplatte"]
    assert (spec.price_min_eur, spec.price_max_eur) == (30, 70) and spec.conditions == ["used"]
    assert spec.category_ids == ["56083", "131553"] and spec.category_names == ["Interne Festplatten", ""]
    assert spec.profile == "festplatten" and spec.ends_on == "2027-01-31"
    assert spec.extra_excludes == ["Green", "Laptop"]
    assert spec.notes == "nur CMR" and spec.buying_options == ["FIXED_PRICE"]
    assert len(load_tasks(config)) == 7  # 4 Startwerte + 2 Demo + neuer Auftrag

    post(app, "/tasks/mein_test/toggle", "")
    assert not next(t for t in load_tasks(config) if t.id == "mein_test").enabled

    status, _, _ = post(app, "/tasks/save", form.replace("original_id=", "original_id=mein_test")
                        .replace("price_max_eur=70", "price_max_eur=90"))
    assert status == 303
    assert next(t for t in load_tasks(config) if t.id == "mein_test").price_max_eur == 90

    post(app, "/tasks/mein_test/delete", "")
    assert all(t.id != "mein_test" for t in load_tasks(config))


def test_invalid_form_shows_errors(app: WebApp) -> None:
    status, body, _ = post(app, "/tasks/save", "label=X&queries=&price_min_eur=abc&buying_options=FIXED_PRICE&conditions=new")
    assert status == 400 and "Mindestens ein Suchbegriff" in body and "Bitte eine Zahl" in body
    status, body, _ = post(app, "/tasks/save", "label=X&queries=4tb&price_min_eur=80&price_max_eur=50"
                           "&buying_options=FIXED_PRICE&conditions=new")
    assert status == 400 and "größer" in body
    status, body, _ = post(app, "/tasks/save", "label=X&queries=4tb&conditions=new")
    assert status == 400 and "Angebotsformat" in body
    status, body, _ = post(app, "/tasks/save", "label=X&queries=4tb&buying_options=FIXED_PRICE&conditions=new"
                           "&ends_on=31.12.2026")
    assert status == 400 and "JJJJ-MM-TT" in body
    status, body, _ = post(app, "/tasks/save", "label=X&queries=4tb&buying_options=FIXED_PRICE&conditions=new"
                           "&profile=gibtsnicht")
    assert status == 400 and "Filterprofil" in body


def test_xss_escaped(app: WebApp, config: Config) -> None:
    post(app, "/tasks/save", "label=%3Cscript%3Ealert(1)%3C/script%3E&queries=4tb&buying_options=FIXED_PRICE&conditions=new")
    _, body, _ = get(app, "/tasks")
    assert "<script>alert(1)</script>" not in body and "&lt;script&gt;" in body


def test_cross_origin_post_rejected(app: WebApp) -> None:
    status, _, _ = post(app, "/tasks/intern_4tb/delete", "", host="192.168.1.5:8094", origin="http://evil.example")
    assert status == 403
    status, _, _ = post(app, "/tasks/intern_4tb/toggle", "", host="192.168.1.5:8094", origin="http://192.168.1.5:8094")
    assert status == 303


def test_basic_auth(config: Config) -> None:
    app = WebApp(config, password="geheim")
    assert get(app, "/")[0] == 401
    good = "Basic " + base64.b64encode(b"admin:geheim").decode()
    bad = "Basic " + base64.b64encode(b"admin:falsch").decode()
    assert get(app, "/", authorization=good)[0] == 200
    assert get(app, "/", authorization=bad)[0] == 401


def test_preview_without_keys(config: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EBAY_CLIENT_ID", raising=False)
    monkeypatch.delenv("EBAY_CLIENT_SECRET", raising=False)
    status, body, _ = get(WebApp(config), "/tasks/intern_4tb/preview")
    assert status == 200 and "API-Schlüssel fehlen" in body


def test_empty_state(config: Config) -> None:
    status, body, _ = get(WebApp(config), "/")
    assert status == 200 and "Noch keine Daten" in body


def test_helpers() -> None:
    assert eur(1234.5) == "1.234,50 €" and eur(None) == "–"
    assert ends_text(None) == ("", "")
    assert ends_text("2000-01-01T00:00:00Z")[0] == "beendet"


def test_spec_validation() -> None:
    with pytest.raises(TaskError) as exc:
        spec_from_dict({"label": "x", "queries": "a", "max_results": 500})
    assert "max_results" in exc.value.errors
    spec = spec_from_dict({"label": "Größe 8 TB!", "queries": "8tb"})
    assert spec.id == "groesse_8_tb" and spec.profile == "allgemein"


def test_compact_list_view_and_cookie(app: WebApp) -> None:
    status, body, headers = get(app, "/?view=list")
    assert status == 200 and '<div class="list">' in body and 'class="row"' in body
    assert headers.get("Set-Cookie", "").startswith("view=list")
    assert 'class="dot good">' in body  # bewertete Eigenschaften als Punkte
    # Cookie merkt sich die Wahl, Links behalten die Ansicht
    _, body2, headers2 = get(app, "/?tab=inbox", cookie="view=list")
    assert 'class="row"' in body2 and "Set-Cookie" not in headers2
    assert "view=list" in body2
    # zurück zu Karten
    _, body3, headers3 = get(app, "/?view=cards", cookie="view=list")
    assert 'class="offer"' in body3 and headers3["Set-Cookie"].startswith("view=cards")


def test_compact_rejected_shows_reason(app: WebApp) -> None:
    _, body, _ = get(app, "/?tab=rejected&view=list")
    assert 'class="reason"' in body and 'class="t-bad"' in body


def test_drawer_navigation(app: WebApp) -> None:
    _, body, _ = get(app, "/")
    assert 'id="drawer"' in body and 'data-menu' in body and 'aria-current=page' in body
    for href in ('href="/"', 'href="/tasks"', 'href="/status"'):
        assert href in body
    assert "aktiv</span>" in body          # Zähler im Menü


def test_tasks_page_is_list_with_plus(app: WebApp) -> None:
    _, body, _ = get(app, "/tasks")
    assert 'href="/tasks/new"' in body and 'aria-label="Neuer Suchauftrag"' in body
    assert body.count('class="jrow"') == len(load_tasks(app.config))
    assert '/tasks/intern_4tb/edit' in body and '/tasks/intern_4tb/delete' in body
    assert "/toggle" not in body           # Pausieren nur noch im Formular
    assert 'class="spark"' in body and "Median" in body


def test_edit_page_market_tile_and_pickup(app: WebApp, config: Config) -> None:
    _, body, _ = get(app, "/tasks/intern_4tb/edit")
    assert "Vergleichspreis" in body and 'name="pickup_radius_km"' in body and "/tasks/intern_4tb/preview" in body
    post(app, "/tasks/save", "original_id=waschmaschine&label=W&queries=waschmaschine&buying_options=FIXED_PRICE"
                             "&conditions=used&pickup_radius_km=40&enabled=1")
    assert next(t for t in load_tasks(config) if t.id == "waschmaschine").pickup_radius_km == 40
    _, body, _ = get(app, "/tasks")
    assert "Abholung ≤ 40 km" in body


def test_market_delta_on_offers(app: WebApp) -> None:
    _, body, _ = get(app, "/")
    assert 'class="delta' in body and "unter Median" in body and "· Median " in body


def test_status_page_checks_and_banner(app: WebApp, config: Config) -> None:
    from ebay_scraper.jsonio import write_json

    _, body, _ = get(app, "/status")
    assert 'class="card checks"' in body and "Letzte KI-Analyse" in body and "Geschätzt pro Lauf" in body
    write_json(config.cache_dir / "last_run.json", {"status": "error", "message": "eBay down",
                                                    "finished_at": "2026-11-25T17:00:00+00:00"})
    _, body, _ = get(app, "/tasks")
    assert 'class="banner bad"' in body and "Letzter Abruf fehlgeschlagen" in body
    _, body, _ = get(app, "/status")
    assert 'class="banner' not in body     # auf der Statusseite selbst kein Banner


def test_theme_switch(app: WebApp) -> None:
    status, _, headers = get(app, "/theme/dark?next=%2Ftasks%3Fmsg%3Dsaved")
    assert status == 303 and headers["Location"] == "/tasks?msg=saved"
    assert headers["Set-Cookie"].startswith("theme=dark")
    _, body, _ = get(app, "/", cookie="theme=dark")
    assert '<html lang="de" data-theme="dark">' in body
    _, body, _ = get(app, "/", cookie="theme=system")
    assert "data-theme=" not in body.split("<head>")[0] and 'media="(prefers-color-scheme: dark)"' in body
    for bad in ("https://evil.example/", "//evil.example", "/x\r\nSet-Cookie: a=b"):
        _, _, headers = get(app, "/theme/light?next=" + quote(bad, safe=""))
        assert headers["Location"] in ("/", "/x"), bad


def test_referrer_policy_keeps_same_origin_posts_working(app: WebApp) -> None:
    # Mit "no-referrer" schicken Browser bei POST "Origin: null" – das würde jedes Speichern blockieren.
    _, body, _ = get(app, "/tasks")
    assert '<meta name="referrer" content="same-origin">' in body
    assert post(app, "/tasks/intern_4tb/delete", "", host="radar:8094", origin="null")[0] == 403
    assert post(app, "/tasks/intern_4tb/toggle", "", host="radar:8094", origin="http://radar:8094")[0] == 303


def test_insights_and_empty_states(app: WebApp, config: Config) -> None:
    _, body, _ = get(app, "/?tab=inbox")
    assert 'class="insights"' in body and "Foto-Warnungen" in body and "Beste Ersparnis" in body
    _, body, _ = get(app, "/?tab=rejected")
    assert "Aussortiert" in body and "meist " in body
    _, body, _ = get(app, "/gibtsnicht")
    assert "Seite nicht gefunden" in body and 'class="empty"' in body
