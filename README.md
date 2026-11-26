# ebay_scraper – eBay-Radar

Sucht täglich auf eBay.de nach Angeboten zu frei definierbaren Suchaufträgen in **beliebigen Kategorien**
(Festplatten, Waschmaschinen, Autos, Smartphones …). Es nutzt nur die **offizielle eBay Browse API**, kein
HTML-Scraping. Direkt danach bewertet **Claude** die Angebote lokal über die Claude-Code-CLI (Login mit deinem
Claude-Abo, kein API-Key) und erstellt je Suchauftrag eine Rangliste der besten Deals. Eine mobilfreundliche
Weboberfläche zeigt alles an.

Alles läuft auf einem Rechner (z. B. Thin Client mit Debian). Die Daten verlassen ihn nicht, GitHub ist nur noch
für den Code da.

```
18:00  daily.sh:  aufräumen → eBay abrufen → Claude analysiert → prüfen → aufräumen
21:00  health:    Wächter – meldet, wenn etwas fehlt (Log, optional Push aufs Handy)
immer  Weboberfläche auf Port 8094
```

Ordner-Vertrag und Dateiformate: [docs/WORKFLOW.md](docs/WORKFLOW.md) · Auftrag an Claude: [prompts/analyse.md](prompts/analyse.md)

## Befehle

| Befehl | Zweck |
|---|---|
| `python -m ebay_scraper check-auth [--fresh]` | eBay-Token + Mini-Suche testen |
| `python -m ebay_scraper fetch [--date JJJJ-MM-TT]` | Abruf nach `inbox/<datum>/` |
| `python -m ebay_scraper fetch --dry-run` | Probelauf mit Mock-Daten nach `.cache/dry-run/` |
| `python -m ebay_scraper analyze` | offene inbox-Tage mit der Claude-CLI analysieren |
| `python -m ebay_scraper analyze --show-command` | nur anzeigen, wie Claude aufgerufen würde (inkl. Prompt) |
| `python -m ebay_scraper health [--notify]` | Gesundheitscheck (Exit 1 bei Problemen) |
| `python -m ebay_scraper cleanup [--dry-run]` | alte Bilder / liegengebliebene inbox-Ordner löschen |
| `python -m ebay_scraper serve [--port 8094] [--demo]` | Weboberfläche starten |
| `python -m ebay_scraper summary [JJJJ-MM-TT]` | Ergebnisse als Text |
| `python3 scripts/validate_results.py JJJJ-MM-TT` | Ergebnis gegen den Vertrag prüfen (nur Standardbibliothek) |

## Weboberfläche

Das Menü klappt über ☰ oben links auf. Auf großen Bildschirmen ist es dauerhaft sichtbar. Unten im Menü
wählst du die Darstellung: System, Hell oder Dunkel (wird gemerkt).

- **Angebote:** drei Ansichten:
  - Empfehlungen der KI: je Suchauftrag eine Rangliste, höchstens 25
  - neue, noch nicht analysierte Angebote
  - aussortierte Angebote

  Umschaltbar zwischen **Karten** und **kompakter Liste**. Ein Tipp öffnet das eBay-Angebot. Die Eigenschaften
  passen sich dem Produkt an (Festplatte: SMART, Betriebsstunden; Auto: Kilometerstand, HU; Waschmaschine:
  Effizienzklasse …): grün = gut, gelb = mittel, rot = schlecht. Dazu zeigt jede Karte, wie viel ein Angebot
  vom **Median** seines Auftrags abweicht („−23 % ggü. Median“).
- **Suchen:** alle Suchaufträge mit Zustand (aktiv, pausiert, abgelaufen), Eckdaten und **Marktpreis-Verlauf**
  (Sparkline, Trend über 30 Tage). Antippen bearbeitet einen Auftrag, der Papierkorb löscht ihn, **+** oben
  rechts legt einen neuen an. Im Formular:
  - Name, Suchbegriffe
  - Kategorien mit Vorschlägen (eBay Taxonomy API)
  - Preisspanne, Sofort-Kaufen/Auktionen, Zustand
  - **Abholung im Umkreis** und **Enddatum**
  - Hinweise für die KI
  - unter „Erweitert“: Filterprofil, Anzahl Treffer und Detailabrufe, Ausschlusswörter

  Das Auge oben rechts startet eine **Vorschau** (Live-Suche).
- **Status:** Gesundheitschecks, API-Verbrauch, letzter Abruf, letzte KI-Analyse, Log. Bei Problemen erscheint
  auf allen Seiten ein Warnbanner, im Menü wird der Punkt bei „Status“ gelb oder rot.

## Entwicklung unter Windows

```powershell
py -3 -m venv .venv
.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest -q
.venv\Scripts\python -m ebay_scraper serve --demo      # http://localhost:8094 mit Mock-Daten
.venv\Scripts\python -m ebay_scraper fetch --dry-run
```

Der Demo-Modus erzeugt in `.cache/demo/` Beispieldaten (Festplatten, Waschmaschine, VW Golf) inkl. simulierter
KI-Bewertung und Marktpreis-Verlauf. `--reset-demo` erzeugt sie neu.

## Einrichtung auf dem Thin Client (Debian)

### 1. eBay-Entwicklerkonto und Production-Keyset

1. Unter <https://developer.ebay.com> registrieren (das kann ein paar Tage dauern, weil eBay prüft).
2. **Application Keys** → ein **Production**-Keyset anlegen.
3. Unter *Alerts & Notifications* die Ausnahme für *Marketplace Account Deletion* beantragen. Das Tool speichert
   keine eBay-Nutzerdaten.
4. **App ID (Client ID)** und **Cert ID (Client Secret)** notieren.

### 2. System und Code

```bash
sudo apt update && sudo apt install -y git python3 python3-venv
sudo timedatectl set-timezone Europe/Berlin       # Cron-Zeiten gelten in Systemzeit!

cd ~
git clone https://github.com/strosca/ebay_scraper.git   # nur Lesen – es wird nichts zurückgepusht
cd ebay_scraper
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
chmod +x scripts/*.sh
cp .env.example .env && chmod 600 .env
nano .env                       # EBAY_CLIENT_ID / EBAY_CLIENT_SECRET (optional WEB_PASSWORD)
nano config.yaml                # location.zip = deine PLZ
.venv/bin/python -m ebay_scraper check-auth
```

Code aktualisieren: `git pull`. Deine Daten (`inbox/`, `state/`, `gems/`, `rejected/`, `.env`) sind von Git
ausgenommen und bleiben dabei erhalten. Die `.env` vom Windows-Rechner kannst du per
`scp .env benutzer@thinclient:~/ebay_scraper/` kopieren.

### 3. Claude Code installieren und anmelden

```bash
curl -fsSL https://claude.ai/install.sh | bash   # installiert nach ~/.local/bin/claude
claude                                           # einmal interaktiv starten, /login ausführen, dann /exit
```

Ohne Browser auf dem Thin Client zeigt `/login` einen Link. Den öffnest du am Handy oder PC und fügst den Code
wieder ein. Der Login gilt für dein Claude-Abo, die Analysen zählen auf dessen Nutzungslimit.

Test:

```bash
.venv/bin/python -m ebay_scraper fetch           # echter Abruf
.venv/bin/python -m ebay_scraper analyze         # Claude bewertet, Ergebnis danach in der Weboberfläche
```

**Kontingent:** Ein Testlauf mit 3 Kandidaten dauerte rund 50 Sekunden (15 Runden). Bei vielen Kandidaten mit
vielen Bildern ist der Verbrauch entsprechend höher. Stellschrauben:
- „An die KI“ je Auftrag (Detailabrufe)
- `output.images_per_item`
- `analysis.model` in `config.yaml` (z. B. `sonnet`)

Bleibt ein Tag liegen, holt der nächste Lauf ihn nach.

### 4. Cron-Einträge

`crontab -e` (Pfade anpassen):

```
0 18 * * * /home/BENUTZER/ebay_scraper/scripts/daily.sh >> /home/BENUTZER/ebay_scraper/logs/cron.log 2>&1
0 21 * * * cd /home/BENUTZER/ebay_scraper && .venv/bin/python -m ebay_scraper health --notify >> logs/cron.log 2>&1
```

`daily.sh` setzt den PATH für `~/.local/bin/claude` selbst und verhindert per `flock`, dass zwei Läufe
gleichzeitig laufen. Den Inbox-Ordner baut der Abruf erst in einem Temp-Ordner und schiebt ihn am Ende an
seinen Platz. Halbe Tage gibt es also nicht.

Optional zum Nachholen, falls das Kontingent um 18 Uhr knapp war:

```
30 23 * * * /home/BENUTZER/ebay_scraper/scripts/analyze.sh >> /home/BENUTZER/ebay_scraper/logs/cron.log 2>&1
```

### 5. Push-Nachrichten (optional)

In `config.yaml` unter `notify.ntfy_url` ein ntfy-Topic eintragen, z. B. `https://ntfy.sh/ebay-radar-<zufall>`,
und auf dem Handy die ntfy-App mit demselben Topic abonnieren. Das Topic ist wie ein Passwort, also lang und
zufällig wählen (oder ntfy selbst hosten). Dann kommt eine Nachricht, wenn der Abruf oder die Analyse fehlschlägt
oder der Wächter um 21:00 etwas findet. Mit `on_success: true` kommen zusätzlich die Top-Deals jeder Analyse.

### 6. Weboberfläche als Dienst

Port 8094 prüfen: `ss -ltn | grep 8094` (keine Ausgabe = frei).

```bash
sed -i "s/BENUTZER/$USER/g" scripts/ebay-scraper-web.service
sudo cp scripts/ebay-scraper-web.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ebay-scraper-web
```

Aufruf: `http://<IP-des-Thin-Clients>:8094`. Auf dem Handy über *Zum Startbildschirm hinzufügen* wie eine App
nutzen. Mit `WEB_PASSWORD` in `.env` ist die Oberfläche passwortgeschützt. Nicht ohne Passwort ins Internet
freigeben. Für Zugriff von unterwegs lieber ein VPN nutzen (z. B. WireGuard oder Tailscale).

## Konfiguration

- `.env`: eBay-Zugangsdaten, optional `WEB_USER` / `WEB_PASSWORD`.
- `config.yaml`:
  - PLZ, API-Limits
  - Startwerte der Suchaufträge
  - **Filterprofile**, Fake-Check (Median-Vergleich)
  - Rangliste (max. 25 je Auftrag)
  - **analysis** (Claude-CLI, Modell, Timeout), **notify** (ntfy)
  - Bildgröße, Aufräumfristen, Web-Port
- `state/tasks.json`: aktuelle Suchaufträge (über die Weboberfläche gepflegt).

### Filterprofile

Der Vorfilter sortiert vor der KI offensichtlichen Müll aus. Das spart API-Calls und Abo-Kontingent.

- **Allgemein** (Standard, für jede Kategorie): defekt, Ersatzteile, Bastler, Attrappen/„nur OVP“, Gesuche,
  „nur Tausch“. Dazu bei Sofort-Kaufen ein Fake-Check: unter 35 % des Median-Preises der übrigen Treffer.
- **Festplatten**: zusätzlich SAS/SSD/Caddy/Kabel/Bundles raus, Markenliste, Kapazitätsprüfung (die
  Kapazität kommt aus dem Suchbegriff, z. B. „8tb“), Mindestpreis je Kapazität und Preis je TB.

Weitere Profile lassen sich in `config.yaml` unter `profiles` mit `extends: allgemein` ergänzen.

## Fehlersuche

| Symptom | Ursache / Lösung |
|---|---|
| `invalid_client` | falsche Keys oder Sandbox-Keys → Production-Keyset in `.env` |
| `HTTP 403` bei der Suche | Keyset hat keinen Zugriff auf die Buy/Browse API |
| „Claude-CLI nicht gefunden“ | Installation (Schritt 3) prüfen; sonst `analysis.claude_command` auf den vollen Pfad setzen |
| Analyse meldet Login-Fehler | auf dem Thin Client `claude` starten und `/login` ausführen |
| Tag „nicht übernommen“ | Claude-Ergebnis verletzt den Vertrag → `python3 scripts/validate_results.py <datum>` zeigt die Gründe; der nächste Lauf versucht es erneut |
| `API-Tagesbudget erreicht` | weniger Detailabrufe oder `daily_call_reserve` anpassen |
| Cron läuft nicht | `grep CRON /var/log/syslog`, Pfade absolut? Skripte ausführbar? |
| Weboberfläche nicht erreichbar | `systemctl status ebay-scraper-web`, Port frei?, Firewall (`ufw allow 8094/tcp`) |

Logs: `logs/ebay_scraper.log` (rotierend) und `logs/cron.log`.
