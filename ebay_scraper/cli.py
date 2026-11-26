"""Kommandozeile: fetch, analyze, cleanup, health, check-auth, serve, summary."""

from __future__ import annotations

import argparse
import dataclasses
import logging
import os
import shutil
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

from .api import AuthError, BudgetExceeded, EbayApiError, EbayClient
from .config import REPO_ROOT, Config, ConfigError, load_config, load_credentials
from .jsonio import write_json
from .log import setup_logging
from .tasks import load_tasks

log = logging.getLogger("ebay_scraper")

DRY_RUN_ROOT = REPO_ROOT / ".cache" / "dry-run"
DEMO_ROOT = REPO_ROOT / ".cache" / "demo"


def _eur(value: Any) -> str:
    try:
        return f"{float(value):,.2f} €".replace(",", "X").replace(".", ",").replace("X", ".")
    except (TypeError, ValueError):
        return "?"


def _parse_date(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Datum im Format JJJJ-MM-TT erwartet, nicht '{text}'") from exc


def _with_root(config: Config, root: Path) -> Config:
    """Gleiche Einstellungen, aber inbox/state/gems/rejected/.cache unter ``root``."""
    root.mkdir(parents=True, exist_ok=True)
    return dataclasses.replace(config, root=root)


# --------------------------------------------------------------------------- check-auth


def cmd_check_auth(config: Config, args: argparse.Namespace) -> int:
    print(f"eBay-Zugang prüfen  ({config.api.environment}, {config.api.marketplace_id}, PLZ {config.zip_code or '–'})")
    if config.zip_is_placeholder:
        print("  [WARNUNG] location.zip in config.yaml ist noch nicht gesetzt – Versandkosten sind dann ungenau.")

    try:
        creds = load_credentials(config.root)
    except ConfigError as exc:
        print(f"  [FEHLER] {exc}")
        return 2
    print(f"  [OK]     Zugangsdaten gefunden (Client-ID: {len(creds.client_id)} Zeichen, Secret: verborgen)")

    client = EbayClient(config, creds)
    try:
        token = client.get_token(force_refresh=args.fresh)
    except AuthError as exc:
        print(f"  [FEHLER] {exc}")
        return 3
    except EbayApiError as exc:
        print(f"  [FEHLER] Token konnte nicht geholt werden: {exc}")
        return 3
    source = "neu angefordert" if client.last_token_was_fresh else "aus Cache"
    print(f"  [OK]     Token erhalten ({source}, gültig bis {time.strftime('%H:%M', time.localtime(token.expires_at))})")

    tasks = [t for t in load_tasks(config) if t.is_active()] or load_tasks(config)
    if not tasks:
        print("  [FEHLER] Kein Suchauftrag vorhanden – bitte in der Weboberfläche einen anlegen.")
        return 4
    spec = dataclasses.replace(tasks[0], max_results=3, buying_options=["FIXED_PRICE"], queries=tasks[0].queries[:1])
    from .search import build_params

    params = build_params(spec, spec.queries[0], "FIXED_PRICE", country=config.country, now=datetime.now(timezone.utc),
                          category_id=spec.category_ids[0] if spec.category_ids else None)
    try:
        result = client.search(params)
    except EbayApiError as exc:
        print(f"  [FEHLER] Testsuche fehlgeschlagen: {exc}")
        if exc.status == 403:
            print("           Hinweis: 403 bedeutet meist, dass das Keyset keinen Zugriff auf die Browse API hat.")
        return 4

    total = result.get("total", 0)
    items = result.get("itemSummaries") or []
    cats = params.get("category_ids", "alle")
    print(f"  [OK]     Testsuche „{spec.queries[0]}“ ({spec.label}, Kategorie {cats}): {total:,} Treffer".replace(",", "."))
    for item in items:
        price = (item.get("price") or {}).get("value")
        ship_opts = item.get("shippingOptions") or []
        ship = (ship_opts[0].get("shippingCost") or {}).get("value") if ship_opts else None
        ship_txt = f"+ {_eur(ship)} Versand" if ship is not None else "+ Versand ?"
        print(f"           {_eur(price):>10} {ship_txt:<18} {item.get('title', '')[:70]}")

    if spec.category_ids:
        try:
            cats = client.category_suggestions(spec.queries[0])
            print(f"  [OK]     Taxonomy API: {len(cats)} Kategorie-Vorschläge für „{spec.queries[0]}“"
                  + (f" (z. B. {cats[0]['name']})" if cats else ""))
        except EbayApiError as exc:
            print(f"  [WARNUNG] Kategorie-Vorschläge nicht verfügbar: {exc}")

    usage = client.usage.get()
    print(f"  API-Calls heute: {usage.get('api_calls', 0)} von {config.api.daily_call_limit}, "
          f"Token-Anfragen: {usage.get('token_requests', 0)} von {config.api.daily_token_limit}")
    print("Alles in Ordnung." if not config.zip_is_placeholder else "Zugang funktioniert – bitte noch die PLZ setzen.")
    return 0


# --------------------------------------------------------------------------- fetch


def _mock_fetch(config: Config, day: date, tasks: list[Any]) -> Any:
    from .fetch import run_fetch
    from .mock import MockEbayClient, mock_image_fetcher

    return run_fetch(config, MockEbayClient(), tasks, day=day, fetch_image=mock_image_fetcher, dry_run=True)


def _print_tree(path: Path, root: Path, max_items: int = 6) -> None:
    print(f"{path.relative_to(root).as_posix()}/")
    entries = sorted(path.iterdir(), key=lambda p: (p.is_dir(), p.name))
    files = [e for e in entries if e.is_file()]
    dirs = [e for e in entries if e.is_dir()]
    for f in files:
        print(f"  {f.name:<22} {f.stat().st_size / 1024:7.1f} KB")
    for d in dirs[:max_items]:
        inner = ", ".join(sorted(p.name for p in d.iterdir()))
        print(f"  {d.name}/  {inner}")
    if len(dirs) > max_items:
        print(f"  … und {len(dirs) - max_items} weitere Artikel-Ordner")


def _record_run(cache: Path, day: date, *, status: str, dry_run: bool, result: Any = None, message: str = "") -> None:
    write_json(cache / "last_run.json", {
        "date": day.isoformat(),
        "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "status": status,
        "message": message,
        "candidates": getattr(result, "candidates", 0),
        "api_calls": getattr(result, "api_calls", 0),
        "errors": getattr(result, "errors", []),
        "dry_run": dry_run,
    })


def cmd_fetch(config: Config, args: argparse.Namespace) -> int:
    day = args.date or date.today()
    tasks = load_tasks(config)
    if args.dry_run:
        out = _with_root(config, DRY_RUN_ROOT)
        print(f"Probelauf mit gemockten Daten → {out.root}")
        result = _mock_fetch(out, day, tasks)
        cache = out.cache_dir
    else:
        from .fetch import run_fetch
        from .images import http_fetcher
        from .notify import send

        out, cache = config, config.cache_dir
        try:
            creds = load_credentials(config.root)
            client = EbayClient(config, creds)
            result = run_fetch(config, client, tasks, day=day, fetch_image=http_fetcher(config.api.timeout_seconds))
        except Exception as exc:  # noqa: BLE001 – festhalten + melden, dann normal weiterwerfen
            _record_run(cache, day, status="error", dry_run=False, message=str(exc)[:500])
            send(config, "eBay-Radar: Abruf fehlgeschlagen", str(exc)[:1000], priority="high", tags=["warning"])
            raise

    _record_run(cache, day, status="ok", dry_run=bool(args.dry_run), result=result)
    print(f"{result.candidates} Kandidaten, {result.api_calls} API-Calls, {len(result.errors)} Fehler → {result.day_dir}")
    if args.dry_run:
        print()
        _print_tree(result.day_dir, out.root)
    return 0


# --------------------------------------------------------------------------- cleanup


def cmd_cleanup(config: Config, args: argparse.Namespace) -> int:
    from .storage import cleanup

    stats = cleanup(config.inbox_dir, [config.gems_dir, config.rejected_dir], date.today(),
                    inbox_days=config.retention.inbox_days, image_days=config.retention.result_images_days,
                    dry_run=args.dry_run)
    prefix = "[Probelauf] " if args.dry_run else ""
    print(f"{prefix}Aufgeräumt: {stats.inbox_dirs_removed} inbox-Ordner, {stats.images_removed} Bilder "
          f"({stats.bytes_freed / 1024 / 1024:.1f} MB)")
    return 0


# --------------------------------------------------------------------------- analyze / health


def cmd_analyze(config: Config, args: argparse.Namespace) -> int:
    from .analyze import build_command, find_claude, pending_days, render_prompt, run_analysis
    from .notify import send
    from .results import format_summary, load_gems

    if args.show_command:
        days = pending_days(config) or ["JJJJ-MM-TT"]
        claude = find_claude(config.analysis.claude_command) or config.analysis.claude_command
        print(" ".join(build_command(config, claude)))
        print(f"\n--- Prompt ({len(days)} Tag(e)) ---\n")
        print(render_prompt(config, days))
        return 0

    res = run_analysis(config)
    print(res.message)
    if res.claude_result:
        log.info("Claude: %s", res.claude_result.strip()[-1500:])
    for day, errs in res.errors.items():
        for e in errs[:10]:
            print(f"  {day}: {e}")
    for day in res.days_ok:
        print(format_summary(config, day))

    if res.status == "error":
        send(config, "eBay-Radar: KI-Analyse fehlgeschlagen", res.message[:1000], priority="high", tags=["warning"])
        return 1
    if res.status == "ok" and config.notify.on_success:
        lines, click = [], None
        for day in res.days_ok:
            for g in load_gems(config, day):
                if g.rank == 1:
                    price = f"{g.total_eur:.2f} €" if g.total_eur is not None else "?"
                    lines.append(f"{g.title[:60]} – {price} ({g.verdict})")
                    click = click or g.ebay_url
        if lines:
            send(config, f"eBay-Radar: {len(lines)} Top-Deal(s)", "\n".join(lines[:8]), tags=["moneybag"], click=click)
    return 0


def cmd_health(config: Config, args: argparse.Namespace) -> int:
    from .health import problems, run_checks
    from .notify import send

    checks = run_checks(config)
    icon = {"ok": "[OK]   ", "info": "[INFO] ", "warn": "[WARN] ", "bad": "[FEHLER]"}
    for c in checks:
        print(f"{icon[c.level]} {c.title}" + (f" – {c.detail}" if c.detail else ""))
    probs = problems(checks)
    if probs and args.notify:
        send(config, "eBay-Radar: Bitte prüfen", "\n".join(f"• {c.title}: {c.detail}".rstrip(": ") for c in probs),
             priority="high" if any(c.level == "bad" for c in probs) else "default", tags=["warning"])
    return 1 if probs else 0


# --------------------------------------------------------------------------- summary


def cmd_summary(config: Config, args: argparse.Namespace) -> int:
    from .results import format_summary, list_days

    days = [d.isoformat() for d in args.day] if args.day else [
        d for d in list_days(config) if (config.gems_dir / f"{d}.json").exists()][:1]
    if not days:
        print("Noch keine Ergebnisse in gems/.")
        return 0
    for d in days:
        print(format_summary(config, d))
    return 0


# --------------------------------------------------------------------------- serve


def _seed_demo_market(demo: Config) -> None:
    """Demo: 30 Tage plausiblen Marktpreis-Verlauf ergänzen (leicht fallend), damit die Sparklines etwas zeigen."""
    import random

    from .market import MarketStore

    store = MarketStore(demo.state_dir / "market.json")
    rnd = random.Random(7)
    for tid, hist in list(store.tasks.items()):
        if not hist:
            continue
        latest = hist[-1]
        for i in range(30, 1, -1):
            factor = 1 + 0.10 * (i / 30) + rnd.uniform(-0.03, 0.03)
            entry = {k: v for k, v in latest.items() if k != "date"}
            entry["median_eur"] = round(latest["median_eur"] * factor, 2)
            entry["p25_eur"] = round(latest["p25_eur"] * factor, 2)
            store.record(tid, (date.today() - timedelta(days=i)).isoformat(), entry)
    store.save()


def _prepare_demo(config: Config) -> Config:
    from .mock import simulate_ai
    from .results import list_days

    from .mock import DEMO_EXTRA_TASKS
    from .tasks import save_tasks, spec_from_dict, tasks_path

    demo = _with_root(config, DEMO_ROOT)
    if not tasks_path(demo).exists():
        save_tasks(demo, load_tasks(demo) + [spec_from_dict(t) for t in DEMO_EXTRA_TASKS])
    if not list_days(demo):
        print("Erzeuge Demo-Daten …")
        tasks = load_tasks(demo)
        yesterday = date.today() - timedelta(days=1)
        _mock_fetch(demo, yesterday, tasks)
        simulate_ai(demo.root, yesterday.isoformat())
        res = _mock_fetch(demo, date.today(), tasks)
        _record_run(demo.cache_dir, date.today(), status="ok", dry_run=True, result=res)
        _seed_demo_market(demo)
    return demo


def cmd_serve(config: Config, args: argparse.Namespace) -> int:
    from dotenv import load_dotenv

    from .web import WebApp, serve

    load_dotenv(config.root / ".env", override=False)
    host = args.host or config.web.host
    port = args.port or config.web.port
    password = os.environ.get("WEB_PASSWORD") or None
    user = os.environ.get("WEB_USER") or "admin"
    if args.demo:
        if args.reset_demo and DEMO_ROOT.exists():
            shutil.rmtree(DEMO_ROOT)
        from .mock import MockEbayClient

        demo = _prepare_demo(config)
        app = WebApp(demo, demo=True, client_factory=MockEbayClient, password=password, user=user)
    else:
        app = WebApp(config, password=password, user=user)
    if not password and host not in ("127.0.0.1", "localhost", "::1"):
        log.info("Hinweis: kein WEB_PASSWORD gesetzt – die Oberfläche ist für alle im LAN offen.")
    try:
        serve(app, host, port)
    except OSError as exc:
        log.error("Port %d nicht verfügbar (%s). Anderen Port mit --port wählen.", port, exc)
        return 6
    return 0


# --------------------------------------------------------------------------- main


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m ebay_scraper",
                                     description="Festplatten-Angebote über die eBay Browse API sammeln.")
    parser.add_argument("-v", "--verbose", action="store_true", help="ausführlichere Ausgabe")
    parser.add_argument("--config", help="Pfad zu config.yaml (Standard: im Repo)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_fetch = sub.add_parser("fetch", help="Angebote holen und nach inbox/<datum>/ schreiben")
    p_fetch.add_argument("--dry-run", action="store_true",
                         help="gemockte Daten, keine API-Aufrufe; schreibt nach .cache/dry-run/")
    p_fetch.add_argument("--date", type=_parse_date, default=None, help="Datum des inbox-Ordners (JJJJ-MM-TT)")
    p_fetch.set_defaults(func=cmd_fetch)

    p_ana = sub.add_parser("analyze", help="offene inbox-Tage mit der Claude-CLI analysieren (lokal)")
    p_ana.add_argument("--show-command", action="store_true", help="nur Befehl und Prompt anzeigen, nichts ausführen")
    p_ana.set_defaults(func=cmd_analyze)

    p_health = sub.add_parser("health", help="Gesundheitscheck (Exit 1 bei Problemen)")
    p_health.add_argument("--notify", action="store_true", help="bei Problemen Push-Nachricht senden (ntfy)")
    p_health.set_defaults(func=cmd_health)

    p_clean = sub.add_parser("cleanup", help="alte Bilder und unverarbeitete inbox-Ordner löschen")
    p_clean.add_argument("--dry-run", action="store_true", help="nur anzeigen, nichts löschen")
    p_clean.set_defaults(func=cmd_cleanup)

    p_auth = sub.add_parser("check-auth", help="Token + Mini-Suche testen")
    p_auth.add_argument("--fresh", action="store_true", help="Token-Cache ignorieren und neues Token holen")
    p_auth.set_defaults(func=cmd_check_auth)

    p_serve = sub.add_parser("serve", help="Weboberfläche starten")
    p_serve.add_argument("--host", help="Adresse (Standard aus config.yaml: web.host)")
    p_serve.add_argument("--port", type=int, help="Port (Standard aus config.yaml: web.port)")
    p_serve.add_argument("--demo", action="store_true", help="mit gemockten Demo-Daten in .cache/demo/")
    p_serve.add_argument("--reset-demo", action="store_true", help="Demo-Daten neu erzeugen")
    p_serve.set_defaults(func=cmd_serve)

    p_sum = sub.add_parser("summary", help="Kurzfassung der KI-Ergebnisse ausgeben")
    p_sum.add_argument("day", nargs="*", type=_parse_date, help="Datum/Daten (Standard: neuestes)")
    p_sum.set_defaults(func=cmd_summary)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    # Windows-Konsole: Umlaute/€ nicht an der Codepage scheitern lassen
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[attr-defined]
        except AttributeError:
            pass

    args = build_parser().parse_args(argv)
    try:
        config = load_config(Path(args.config) if args.config else None)
    except ConfigError as exc:
        print(f"Konfigurationsfehler: {exc}", file=sys.stderr)
        return 2

    setup_logging(config.logs_dir, verbose=args.verbose)
    log.debug("Befehl: %s", args.command)
    try:
        return int(args.func(config, args))
    except BudgetExceeded as exc:
        log.error("%s", exc)
        return 5
    except ConfigError as exc:
        log.error("Konfigurationsfehler: %s", exc)
        return 2
    except EbayApiError as exc:
        log.error("eBay-Fehler: %s", exc)
        return 4
    except KeyboardInterrupt:
        log.warning("Abgebrochen.")
        return 130
    except Exception:  # noqa: BLE001 – letzte Linie: verständlich loggen statt Traceback-Chaos
        log.exception("Unerwarteter Fehler")
        return 1
