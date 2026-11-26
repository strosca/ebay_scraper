# ebay_scraper – eBay-Radar

Sucht täglich auf eBay.de nach Angeboten zu frei definierbaren Suchaufträgen in **beliebigen Kategorien**
(Festplatten, Waschmaschinen, Autos, Smartphones …). Es nutzt nur die **offizielle eBay Browse API**, kein
HTML-Scraping. Rohdaten und Bilder landen im Git-Repo, eine Cloud-KI bewertet sie und erstellt je Suchauftrag
eine Rangliste der besten Deals, und eine mobilfreundliche Weboberfläche zeigt alles an.

```
18:00  Thin Client   fetch  → inbox/<datum>/ + state/  → git push
19:00  Cloud-KI      inbox/ analysieren → gems/ + rejected/ → git push
20:00  Thin Client   git pull → Zusammenfassung ins Log
immer  Thin Client   Weboberfläche auf Port 8094 (Angebote, Suchaufträge, Status)
```

Den Ordner-Vertrag zwischen Thin Client und KI beschreibt [docs/WORKFLOW.md](docs/WORKFLOW.md), den Prompt
für die tägliche KI-Aufgabe [docs/KI_AUFGABE.md](docs/KI_AUFGABE.md).

## Befehle

| Befehl | Zweck |
|---|---|
| `python -m ebay_scraper check-auth [--fresh]` | Token + Mini-Suche testen |
| `python -m ebay_scraper fetch [--date JJJJ-MM-TT]` | täglicher Abruf nach `inbox/<datum>/` |
| `python -m ebay_scraper fetch --dry-run` | Probelauf mit Mock-Daten nach `.cache/dry-run/` |
| `python -m ebay_scraper cleanup [--dry-run]` | alte Bilder / liegengebliebene inbox-Ordner löschen |
| `python -m ebay_scraper serve [--port 8094] [--demo]` | Weboberfläche starten |
| `python -m ebay_scraper summary [JJJJ-MM-TT]` | KI-Ergebnisse als Text |
| `python scripts/validate_results.py JJJJ-MM-TT` | KI-Ergebnis gegen den Vertrag prüfen (nur Standardbibliothek) |

## Weboberfläche

- **Angebote**: Empfehlungen der KI (je Suchauftrag eine Rangliste, höchstens 25), neue (noch nicht
  analysierte) und aussortierte Angebote, filterbar nach Tag und Suchauftrag. Jede Karte führt per Tipp direkt
  zum eBay-Angebot. Die Chips zeigen die Eigenschaften, die für das jeweilige Produkt zählen, zum Beispiel:
  - Festplatte: SMART, Betriebsstunden, CMR/SMR
  - Auto: Kilometerstand, Erstzulassung, HU
  - Waschmaschine: Effizienzklasse, Fassungsvermögen

  Die KI wählt und bewertet sie: grün = gut, gelb = mittel, rot = schlecht. Vor der Analyse zeigt „Neu“ die
  automatisch erkannten Werte.
- **Suchen**: Suchaufträge anlegen, bearbeiten, pausieren, löschen. Felder: Name, Suchbegriffe
  (eine Variante pro Zeile), **Kategorien** (Suche mit Vorschlägen über die eBay Taxonomy API, mehrere
  möglich, leer = alle), Preisspanne, Sofort-Kaufen/Auktionen, Zustand, **Enddatum**, Hinweise für die KI.
  Unter „Erweitert“: Filterprofil, Anzahl Treffer/Detailabrufe, eigene Ausschlusswörter.
  Mit **Vorschau** läuft die Suche sofort live (ohne Detailabruf), damit du siehst, was der Filter durchlässt.
- **Status**: API-Verbrauch heute, letzter Abruf, Einrichtung, letzte Log-Zeilen.

Suchaufträge werden in `state/tasks.json` gespeichert und beim nächsten 18-Uhr-Lauf mitgepusht.
So sieht auch die Cloud-KI die Aufträge und deren Hinweise. Die Startwerte stehen in
`config.yaml` unter `searches`.

## Entwicklung unter Windows

```powershell
py -3 -m venv .venv
.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest -q
.venv\Scripts\python -m ebay_scraper serve --demo      # http://localhost:8094 mit Mock-Daten
.venv\Scripts\python -m ebay_scraper fetch --dry-run
```

Der Demo-Modus erzeugt in `.cache/demo/` zwei Tage Beispieldaten (Festplatten, Waschmaschine, VW Golf)
inkl. simulierter KI-Bewertung.
`--reset-demo` erzeugt sie neu. Vom Handy im selben WLAN: `http://<IP-des-PCs>:8094`
(eventuell die Windows-Firewall für Python freigeben).

## Einrichtung auf dem Thin Client (Debian)

### 1. eBay-Entwicklerkonto und Production-Keyset

1. Unter <https://developer.ebay.com> registrieren (das kann ein paar Tage dauern, weil eBay prüft).
2. **Application Keys** → ein **Production**-Keyset anlegen.
3. eBay verlangt für Production-Keys eine Einstellung zu *Marketplace Account Deletion*. Dieses
   Tool speichert keine eBay-Nutzerdaten, also unter *Alerts & Notifications* die Ausnahme
   (*exempted from Marketplace Account Deletion*) beantragen.
4. **App ID (Client ID)** und **Cert ID (Client Secret)** notieren. Die Sandbox-Keys funktionieren nicht.

### 2. System vorbereiten

```bash
sudo apt update && sudo apt install -y git python3 python3-venv
sudo timedatectl set-timezone Europe/Berlin       # Cron-Zeiten gelten in Systemzeit!
timedatectl                                        # prüfen
```

### 3. SSH-Deploy-Key für GitHub (Schreibrechte)

```bash
ssh-keygen -t ed25519 -f ~/.ssh/ebay_scraper_deploy -N "" -C "thinclient-ebay_scraper"
cat ~/.ssh/ebay_scraper_deploy.pub
```

Den öffentlichen Schlüssel auf GitHub eintragen: Repo → *Settings* → *Deploy keys* → *Add deploy key*
→ **„Allow write access“ anhaken**.

`~/.ssh/config` ergänzen:

```
Host github-ebay
    HostName github.com
    User git
    IdentityFile ~/.ssh/ebay_scraper_deploy
    IdentitiesOnly yes
```

Test: `ssh -T github-ebay` → „Hi strosca/ebay_scraper! You've successfully authenticated…“

### 4. Repo klonen, venv, Zugangsdaten

```bash
cd ~
git clone github-ebay:strosca/ebay_scraper.git
cd ebay_scraper
git config user.name "Thin Client"
git config user.email "thinclient@localhost"
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
chmod +x scripts/*.sh
cp .env.example .env && chmod 600 .env
nano .env                       # EBAY_CLIENT_ID / EBAY_CLIENT_SECRET (optional WEB_PASSWORD)
nano config.yaml                # location.zip = deine PLZ
```

Die `.env` vom Windows-Rechner wird **nicht** über Git übertragen. Entweder neu ausfüllen oder
per `scp .env benutzer@thinclient:~/ebay_scraper/` kopieren.

### 5. Zugang testen

```bash
.venv/bin/python -m ebay_scraper check-auth
.venv/bin/python -m ebay_scraper fetch --dry-run     # Probelauf ohne API
```

### 6. Cron-Einträge

`crontab -e`:

```
0 18 * * * /home/BENUTZER/ebay_scraper/scripts/fetch_and_push.sh >> /home/BENUTZER/ebay_scraper/logs/cron.log 2>&1
0 20 * * * /home/BENUTZER/ebay_scraper/scripts/pull_results.sh >> /home/BENUTZER/ebay_scraper/logs/cron.log 2>&1
```

Die Skripte nutzen `flock`, damit sich die Läufe nie überschneiden. Sie brechen bei Fehlern ab,
bevor etwas committet wird. Den inbox-Ordner baut `fetch` erst in einem Temp-Ordner und schiebt
ihn am Ende an seinen Platz.

Einmal von Hand testen: `scripts/fetch_and_push.sh` (das pusht echte Daten).

### 7. Tägliche KI-Aufgabe (19:00)

Eine geplante Claude-Aufgabe (Cloud) mit Zugriff auf dieses Repository anlegen, täglich 19:00 Europe/Berlin,
und als Prompt den Abschnitt „Prompt“ aus [docs/KI_AUFGABE.md](docs/KI_AUFGABE.md) verwenden. Die Aufgabe
braucht Schreibrechte auf das Repo (Push nach `main`). Um 20:00 holt `pull_results.sh` das Ergebnis, prüft es mit
`scripts/validate_results.py` und schreibt eine Zusammenfassung ins Log.

### 8. Weboberfläche als Dienst

Port 8094 prüfen: `ss -ltn | grep 8094` (keine Ausgabe = frei). Anderer Port: `web.port` in
`config.yaml` oder `serve --port …`.

```bash
sed -i "s/BENUTZER/$USER/g" scripts/ebay-scraper-web.service
sudo cp scripts/ebay-scraper-web.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ebay-scraper-web
systemctl status ebay-scraper-web
```

Aufruf: `http://<IP-des-Thin-Clients>:8094`. Auf dem Handy über *Zum Startbildschirm hinzufügen*
wie eine App nutzen.

**Sicherheit:** Die Oberfläche ist für das LAN gedacht. Mit `WEB_PASSWORD` in `.env` ist sie per
Passwort geschützt. Nicht ohne Passwort ins Internet freigeben. Für Zugriff von unterwegs lieber
VPN (z. B. WireGuard/Tailscale) nutzen.

## Konfiguration

- `.env`: eBay-Zugangsdaten, optional `WEB_USER` / `WEB_PASSWORD`.
- `config.yaml`: PLZ, API-Limits, Startwerte der Suchaufträge, **Filterprofile**, Fake-Check
  (Median-Vergleich), Rangliste (max. 25 je Auftrag), Bildgröße, Aufräumfristen, Web-Port.

### Filterprofile

Der Vorfilter sortiert vor der KI offensichtlichen Müll aus. Das spart API-Calls und KI-Zeit. Jeder Suchauftrag
wählt ein Profil:

- **Allgemein** (Standard, für jede Kategorie): defekt, Ersatzteile, Bastler, Attrappen/„nur OVP“, Gesuche,
  „nur Tausch“. Dazu bei Sofort-Kaufen ein Fake-Check: unter 35 % des Median-Preises der übrigen Treffer.
- **Festplatten**: zusätzlich SAS/SSD/Caddy/Kabel/Bundles raus, Markenliste, Kapazitätsprüfung (die
  Kapazität kommt aus dem Suchbegriff, z. B. „8tb“), Mindestpreis je Kapazität und Preis je TB.

Weitere Profile (z. B. für Smartphones: „iCloud gesperrt“ raus) lassen sich in `config.yaml` unter
`profiles` mit `extends: allgemein` ergänzen.
- `state/tasks.json`: aktuelle Suchaufträge (über die Weboberfläche gepflegt).

Laufzeitdaten wie Token-Cache, API-Zähler und letzter Lauf liegen in `.cache/` und werden nicht committet.

## Fehlersuche

| Symptom | Ursache / Lösung |
|---|---|
| `invalid_client` | falsche Keys oder Sandbox-Keys → Production-Keyset in `.env` |
| `HTTP 403` bei der Suche | Keyset hat keinen Zugriff auf die Buy/Browse API |
| `API-Tagesbudget erreicht` | `daily_call_limit`/`daily_call_reserve` in `config.yaml` oder weniger Detailabrufe |
| Push schlägt fehl | `ssh -T github-ebay`, Deploy-Key mit Schreibrecht? |
| Cron läuft nicht | `grep CRON /var/log/syslog`, Pfade absolut? Skripte ausführbar? |
| Weboberfläche nicht erreichbar | `systemctl status ebay-scraper-web`, Port frei?, Firewall (`ufw allow 8094/tcp`) |

Logs: `logs/ebay_scraper.log` (rotierend) und `logs/cron.log`.
