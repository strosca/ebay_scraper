"""Lokale KI-Analyse: ruft die Claude-Code-CLI headless auf (Login über das Claude-Abo, kein API-Key).

Ablauf von ``python -m ebay_scraper analyze``:

1. offene Tage suchen (``inbox/<datum>/`` mit index.json), ältester zuerst
2. Prompt aus prompts/analyse.md füllen und ``claude -p`` im Projektordner starten –
   eingeschränkt: nur Lesen/Schreiben im Projekt + das Prüfskript, keine Shell, kein Web, keine MCP-Server
3. je Tag prüfen (validate.py); wenn gültig: Vorschaubilder nach gems/ kopieren und inbox/<datum>/ löschen
4. Ergebnis in .cache/last_analysis.json festhalten (Statusseite, Gesundheitscheck)

Claude selbst löscht und kopiert nichts – das erledigt dieses Modul nach erfolgreicher Prüfung.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .config import Config
from .jsonio import read_json, write_json
from .storage import IMAGE_EXTS, parse_day
from .validate import validate_day

log = logging.getLogger(__name__)

TOOLS = "Read,Write,Edit,Glob,Grep,Bash"
VALIDATE_CMD = "python3 scripts/validate_results.py"
ALLOWED_TOOLS = f"Read,Write,Edit,Glob,Grep,Bash({VALIDATE_CMD} *)"


@dataclass
class AnalysisResult:
    status: str                      # ok | nothing | error
    days: list[str] = field(default_factory=list)
    days_ok: list[str] = field(default_factory=list)
    errors: dict[str, list[str]] = field(default_factory=dict)
    message: str = ""
    started_at: str = ""
    finished_at: str = ""
    duration_seconds: float = 0.0
    num_turns: int | None = None
    cost_usd: float | None = None
    claude_result: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------- Bausteine


def pending_days(config: Config) -> list[str]:
    if not config.inbox_dir.is_dir():
        return []
    return sorted(p.name for p in config.inbox_dir.iterdir()
                  if p.is_dir() and parse_day(p.name) and (p / "index.json").exists())


def find_claude(command: str) -> str | None:
    """Pfad zur CLI – auch im Cron, wo ~/.local/bin oft nicht im PATH ist."""
    if os.path.isabs(command) and os.path.exists(command):
        return command
    found = shutil.which(command)
    if found:
        return found
    for cand in (Path.home() / ".local" / "bin" / command, Path.home() / ".claude" / "local" / command):
        if cand.exists():
            return str(cand)
    return None


def render_prompt(config: Config, days: list[str]) -> str:
    template = (config.root / config.analysis.prompt_file).read_text(encoding="utf-8")
    day_list = "\n".join(f"- `inbox/{d}/` (Übersicht: `inbox/{d}/digest.md`)" for d in days)
    now = datetime.now().astimezone()
    weekday = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"][now.weekday()]
    now_text = (f"{weekday}, {now:%d.%m.%Y %H:%M} Uhr Ortszeit "
                f"(= {now.astimezone(timezone.utc):%Y-%m-%d %H:%M} UTC)")
    return (template.replace("{{TAGE}}", day_list)
            .replace("{{JETZT}}", now_text)
            .replace("{{MAX_RANKING}}", str(config.ranking.max_entries_per_task))
            .replace("{{VALIDATE_CMD}}", VALIDATE_CMD))


def build_command(config: Config, claude_path: str) -> list[str]:
    cmd = [
        claude_path, "-p",
        "--restricted",                 # Dateiwerkzeuge nur im Projektordner, keine Nutzer-/Projekt-Settings
        "--strict-mcp-config",          # keine MCP-Server
        "--no-session-persistence",
        "--output-format", "json",
        "--tools", TOOLS,
        "--allowedTools", ALLOWED_TOOLS,
        "--permission-mode", "dontAsk",  # alles, was nicht erlaubt ist, wird abgelehnt statt nachgefragt
    ]
    if config.analysis.model:
        cmd += ["--model", config.analysis.model]
    return cmd


def copy_previews(config: Config, day: str) -> int:
    """Kopiert je Empfehlung das gewählte (oder erste) Bild nach gems/<datum>/<id>/."""
    gems = read_json(config.gems_dir / f"{day}.json", default={}) or {}
    copied = 0
    for g in gems.get("items", []):
        lid = str(g.get("legacy_item_id") or "")
        src_dir = config.inbox_dir / day / lid
        if not lid or not src_dir.is_dir():
            continue
        name = g.get("preview_image")
        src = src_dir / name if name else None
        if src is None or not src.is_file():
            images = sorted(p for p in src_dir.iterdir() if p.suffix.lower() in IMAGE_EXTS)
            src = images[0] if images else None
        if src is None:
            continue
        dest = config.gems_dir / day / lid
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest / src.name)
        copied += 1
    return copied


def finalize_day(config: Config, day: str) -> list[str]:
    """Prüft einen Tag; bei Erfolg Vorschaubilder kopieren und inbox/<datum>/ löschen."""
    if not (config.gems_dir / f"{day}.json").exists():
        return [f"Für {day} wurde kein Ergebnis geschrieben (gems/{day}.json fehlt)."]
    errors = validate_day(day, config.root)
    if errors:
        return errors
    copy_previews(config, day)
    shutil.rmtree(config.inbox_dir / day)
    log.info("Tag %s analysiert, geprüft und aus inbox/ entfernt", day)
    return []


# --------------------------------------------------------------------------- Lauf


Runner = Callable[..., subprocess.CompletedProcess]


def run_analysis(config: Config, *, runner: Runner = subprocess.run) -> AnalysisResult:
    started = time.monotonic()
    res = AnalysisResult(status="nothing", started_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    days = pending_days(config)
    res.days = days
    if not days:
        res.message = "Nichts zu tun – keine offenen Tage in inbox/."
        return _finish(config, res, started)

    claude = find_claude(config.analysis.claude_command)
    if not claude:
        res.status = "error"
        res.message = (f"Claude-CLI „{config.analysis.claude_command}“ nicht gefunden. "
                       "Installation und Login siehe README (Abschnitt Claude Code).")
        return _finish(config, res, started)

    prompt = render_prompt(config, days)
    cmd = build_command(config, claude)
    log.info("Starte Claude-Analyse für %s", ", ".join(days))
    log.debug("Befehl: %s", " ".join(cmd))
    try:
        proc = runner(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8", errors="replace",
                      cwd=str(config.root), timeout=config.analysis.timeout_minutes * 60)
    except subprocess.TimeoutExpired:
        res.status = "error"
        res.message = f"Claude-Analyse nach {config.analysis.timeout_minutes} Minuten abgebrochen (Timeout)."
        proc = None
    except OSError as exc:
        res.status = "error"
        res.message = f"Claude-CLI konnte nicht gestartet werden: {exc}"
        proc = None

    claude_ok = False
    if proc is not None:
        payload = _parse_json(proc.stdout)
        res.claude_result = str(payload.get("result") or proc.stdout or "")[-4000:]
        res.num_turns = payload.get("num_turns")
        res.cost_usd = payload.get("total_cost_usd")
        claude_ok = proc.returncode == 0 and not payload.get("is_error")
        if not claude_ok:
            detail = (payload.get("result") or proc.stderr or proc.stdout or "").strip()[-600:]
            res.message = f"Claude meldet einen Fehler (Exit {proc.returncode}): {detail}"
            if "login" in detail.lower() or "auth" in detail.lower():
                res.message += " – ggf. auf dem Thin Client einmal `claude` starten und /login ausführen."
        log.info("Claude fertig: Exit %s, %s Runden", proc.returncode, res.num_turns)

    # Auch nach einem Abbruch: fertige Tage übernehmen
    for day in days:
        errors = finalize_day(config, day)
        if errors:
            res.errors[day] = errors
            log.warning("Tag %s nicht übernommen: %s", day, " | ".join(errors[:5]))
        else:
            res.days_ok.append(day)

    if res.days_ok and not res.errors and claude_ok:
        res.status = "ok"
        res.message = f"{len(res.days_ok)} Tag(e) analysiert: {', '.join(res.days_ok)}"
    else:
        res.status = "error"
        if not res.message:
            res.message = (f"{len(res.errors)} Tag(e) ohne gültiges Ergebnis: {', '.join(res.errors)}"
                           if res.errors else "Analyse unvollständig.")
    return _finish(config, res, started)


def _parse_json(stdout: str) -> dict[str, Any]:
    text = (stdout or "").strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        # zur Sicherheit: letzte JSON-Zeile nehmen
        for line in reversed(text.splitlines()):
            try:
                data = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
        else:
            return {}
    return data if isinstance(data, dict) else {}


def _finish(config: Config, res: AnalysisResult, started: float) -> AnalysisResult:
    res.finished_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    res.duration_seconds = round(time.monotonic() - started, 1)
    write_json(config.cache_dir / "last_analysis.json", res.to_dict())
    return res
