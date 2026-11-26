# Workflow & Ordner-Vertrag (eBay-Radar)

Alles läuft lokal auf dem Thin Client. Dieses Dokument ist verbindlich für **beide** Beteiligten:

- das **Programm** (`python -m ebay_scraper …`, per Cron) und
- die **KI-Analyse**: die Claude-Code-CLI im Headless-Modus, gestartet von `ebay_scraper analyze`.
  Ihr Auftrag steht in [prompts/analyse.md](../prompts/analyse.md).

Das Tool ist **nicht auf ein Produkt festgelegt**: Jeder Suchauftrag kann eine beliebige eBay-Kategorie
betreffen (Festplatten, Waschmaschinen, Autos, Smartphones …).

## Ablauf (Cron, Europe/Berlin)

| Uhrzeit | Was |
|---|---|
| 18:00 | `scripts/daily.sh`: `cleanup` → `fetch` (eBay → `inbox/<datum>/`) → `analyze` (Claude → `gems/` + `rejected/`) |
| 21:00 | `health --notify`: meldet, wenn etwas fehlt oder fehlgeschlagen ist (Log, optional Push) |
| jederzeit | Weboberfläche liest dieselben Ordner, Ergebnisse sind sofort sichtbar |

`analyze` bearbeitet **alle** offenen inbox-Tage. Ist das Abo-Kontingent einmal erschöpft, holt der nächste Lauf
(oder `scripts/analyze.sh` von Hand) die liegengebliebenen Tage nach.

### Wie `analyze` Claude aufruft

```
claude -p --restricted --strict-mcp-config --no-session-persistence --output-format json
       --tools Read,Write,Edit,Glob,Grep,Bash
       --allowedTools "Read,Write,Edit,Glob,Grep,Bash(python3 scripts/validate_results.py *)"
       --permission-mode dontAsk            (Prompt per stdin, Arbeitsordner = Projektordner)
```

- `--restricted`: Die Dateiwerkzeuge sind auf den Projektordner beschränkt. Nutzer- und Projekt-Einstellungen
  werden ignoriert, kein WebFetch.
- Als Befehl ist nur das Prüfskript erlaubt. Alles andere wird ohne Rückfrage abgelehnt (`dontAsk`).
- Login: dein Claude-Abo (einmal `claude` starten und `/login` ausführen), **kein API-Key**.

Nach dem Lauf prüft das Programm jeden Tag erneut (`ebay_scraper/validate.py`). Nur wenn er gültig ist, werden die
Vorschaubilder nach `gems/<datum>/<id>/` kopiert und `inbox/<datum>/` gelöscht. Ungültige Tage bleiben liegen und
werden gemeldet.

## Ordner-Vertrag

| Ordner       | Programm                                      | Claude                                     |
|--------------|-----------------------------------------------|--------------------------------------------|
| `inbox/`     | schreibt `inbox/<datum>/`; löscht ihn nach erfolgreicher Analyse (oder nach 3 Tagen) | **liest** |
| `state/`     | schreibt `tasks.json`, `seen.json`, `market.json`, `photo_hashes.json` | nicht anfassen |
| `gems/`      | kopiert Vorschaubilder; löscht Bilder nach 14 Tagen | **schreibt** `gems/<datum>.json` + `.md` |
| `rejected/`  | löscht Bilder nach 14 Tagen                   | **schreibt** `rejected/<datum>.json`       |
| Code, `docs/`, `prompts/`, `config.yaml` | –                 | nicht anfassen                             |

Regeln für Claude:

1. Nur `gems/<datum>.json`, `gems/<datum>.md` und `rejected/<datum>.json` schreiben. Nichts löschen.
2. **Jeder** Kandidat aus `inbox/<datum>/index.json` steht danach genau einmal in `gems/` oder `rejected/`.
3. Ergebnis-Dateien tragen das Datum des **inbox-Ordners**.
4. Vor dem Ende `python3 scripts/validate_results.py <datum>` ausführen, bis `[OK]` kommt.

## Suchaufträge

Die Suchaufträge werden in der Weboberfläche gepflegt und liegen in `state/tasks.json`
(Startwerte: `searches` in `config.yaml`). Jeder Auftrag hat eine `id`, die in allen Dateien als `search_id`
auftaucht. Die Aufträge eines Laufs stehen in `inbox/<datum>/index.json` unter `tasks`:

| Feld | Bedeutung |
|---|---|
| `label` | Anzeigename |
| `queries` | Suchbegriffe |
| `category_ids` / `category_names` | eBay-Kategorien (leer = alle) |
| `profile` / `profile_label` | Filterprofil des Vorfilters (z. B. `allgemein`, `festplatten`) |
| `price_min_eur` / `price_max_eur` | Preisspanne (Artikelpreis) |
| `conditions`, `buying_options` | Zustände / Sofort-Kaufen, Auktionen |
| `pickup_radius_km` | nur Abholung im Umkreis der PLZ (sonst `null`) |
| `ends_on` | letzter Suchtag (abgelaufene Aufträge laufen nicht mehr) |
| **`notes`** | **Wünsche des Nutzers für die Analyse**, haben Vorrang |
| `market` | Vergleichspreis des Tages, siehe unten |
| `max_ranking` | höchstens so viele Empfehlungen je Auftrag (Standard 25) |

## Eingabe: `inbox/<YYYY-MM-DD>/`

```
inbox/2026-11-25/
  digest.md             # kompakte Übersicht aller Aufträge und Kandidaten – zuerst lesen
  index.json            # tasks, candidates (Kurzinfo + Pfad), max_ranking_per_task, Laufzeit, API-Calls, errors
  prefilter_log.json    # vor dem Detailabruf aussortierte Treffer mit Grund
  <legacyItemId>/
    item.json           # aufbereitete getItem-Daten + berechnete Felder
    description.txt     # Beschreibung als Text (HTML entfernt)
    img_01.jpg ...      # bis zu 8 Bilder, max. 1600 px, ohne EXIF
```

### Felder in `item.json`

| Feld               | Bedeutung                                                              |
|--------------------|------------------------------------------------------------------------|
| `search_id`, `search_label` | Suchauftrag                                                   |
| `title`, `condition`, `condition_description` | Angebotstext und Zustand                    |
| `category_id`, `category_path` | eBay-Kategorie (Pfad mit `|` getrennt)                     |
| `price_eur`        | Artikelpreis (bei Auktionen: aktuelles Gebot)                          |
| `shipping_eur`     | günstigste Versandoption nach DE (`null` = unbekannt / Abholung)       |
| `coupon`           | `{code, amount_eur, percent, expires_at, message}` oder `null`         |
| `total_eur`        | Preis + Versand − Gutschein                                            |
| `unit_price`       | Preis je Einheit, nur bei passendem Profil, z. B. `{"value": 13.2, "unit": "€/TB", "quantity": 4}`, sonst `null` |
| `market`           | `{median_eur, p25_eur, count, delta_pct}`: Vergleich mit dem Median des Auftrags am selben Tag (`delta_pct` negativ = günstiger) |
| `is_auction`, `bid_count`, `ends_at` | Auktion, Gebote, Ende (ISO 8601, UTC)                |
| `seller`           | `{username, feedback_score, feedback_percentage, account_type}`        |
| `seller_type`      | `BUSINESS` / `INDIVIDUAL` / `null`                                     |
| `returns_accepted`, `return_period` | Rücknahme                                             |
| `item_location`    | Artikelstandort                                                        |
| `first_seen`, `price_history` | erstes Auftauchen, Preisverlauf `[{date, total_eur}]`       |
| `photo_duplicates` | gleiches **Foto** bei anderen Verkäufern: `[{legacy_item_id, seller, date, image, distance}]` (siehe unten) |
| `ebay_url`         | Link zum Angebot                                                       |
| `aspects`          | alle Artikelmerkmale von eBay                                          |
| `extracted_hints`  | Vorauswertung, siehe unten                                             |
| `images`, `image_urls` | lokale Bilddateien bzw. eBay-Originale                             |
| `raw`              | vollständige getItem-Antwort von eBay                                  |

### Vergleichspreis (`market`)

Bei jedem Abruf speichert das Programm je Auftrag den Median und das untere Quartil der Gesamtpreise aller
Sofort-Kaufen-Angebote, die den Vorfilter überstanden haben, in `state/market.json`. Daraus entstehen der
Verlauf (Sparklines in der Oberfläche) und `delta_pct` je Angebot.

Hinweis: eBay liefert die günstigsten `max_results` Treffer. Der Median beschreibt also diese Auswahl. Als Vergleich
zwischen den Angeboten und über die Zeit taugt er trotzdem.

### Foto-Dubletten (`photo_duplicates`)

Für jedes **echte Foto** wird ein 256-Bit-Fingerabdruck (dHash) gespeichert (60 Tage, `state/photo_hashes.json`).
Taucht dasselbe Foto bei einem **anderen Verkäufer** auf, steht das hier und als Warnung in der Vorauswertung.
Flache Bilder (Screenshots, Freisteller auf Weiß, Herstellerbilder) werden bewusst nicht verglichen, weil zwei
verschiedene CrystalDiskInfo-Screenshots praktisch denselben Fingerabdruck hätten. Bei Händlern mit Katalogbildern
ist eine Dublette normal, bei Privatverkäufern ein starkes Betrugsindiz. Claude beurteilt das im Einzelfall.

### `extracted_hints` – Vorauswertung je Produktart

```json
{
  "kinds": ["festplatte"],
  "fields": [
    {"key": "photo_duplicates", "label": "Foto", "value": ["110000040000"], "display": "auch bei 1 anderem Verkäufer",
     "source": "bilder", "flag": "warn"},
    {"key": "power_on_hours", "label": "Betriebsstunden", "value": 12345, "display": "12.345 h",
     "source": "beschreibung", "flag": null}
  ]
}
```

| Produktart (`kinds`) | typische `key`s |
|---|---|
| immer | `brand`, `model`, `mpn`, `year`, `warranty`, `invoice`, `original_packaging`, ggf. `photo_duplicates` |
| `festplatte` | `capacity_tb`, `power_on_hours`, `power_cycles`, `reallocated_sectors`, `pending_sectors`, `uncorrectable_sectors`, `bad_sectors`, `model_number`, `recording` |
| `fahrzeug` | `mileage_km`, `first_registration`, `inspection_until`, `power`, `fuel`, `transmission`, `owners`, `accident_free`, `accident_damage` |
| `haushaltsgeraet` | `energy_class`, `capacity`, `spin_rpm` |

`flag`: `"bad"` = offensichtliches Warnsignal, `"warn"` = Hinweis, sonst `null`. Alles ist **ungeprüft**.

## Ausgabe der KI

### `gems/<datum>.json`

**Eine Rangliste pro Suchauftrag**: `rank` beginnt je `search_id` bei 1, höchstens `max_ranking` (Standard 25)
Einträge je Auftrag.

```json
{
  "date": "2026-11-25",
  "analyzed_at": "2026-11-25T18:12:40+01:00",
  "source": "inbox/2026-11-25",
  "items": [
    {
      "search_id": "intern_4tb",
      "rank": 1,
      "legacy_item_id": "123456789012",
      "title": "Seagate IronWolf 4TB ST4000VN008 …",
      "ebay_url": "https://www.ebay.de/itm/123456789012",
      "total_eur": 52.90,
      "unit_price": {"value": 13.23, "unit": "€/TB"},
      "is_auction": false,
      "ends_at": null,
      "verdict": "kaufen",
      "score": 87,
      "headline": "Günstigste CMR-Platte, SMART einwandfrei",
      "reasoning": "2–4 Sätze: Preis im Vergleich, Zustand, geprüfte Eigenschaften, Verkäufer, Rückgabe.",
      "attributes": [
        {"label": "SMART", "value": "gut", "rating": "good", "note": "Screenshot geprüft"},
        {"label": "Betriebsstunden", "value": "18.234 h", "rating": "good"},
        {"label": "Aufzeichnung", "value": "CMR", "rating": "good"}
      ],
      "risks": ["Privatverkauf, keine Rücknahme"],
      "preview_image": "img_03.jpg"
    }
  ]
}
```

- Pflichtfelder: `search_id`, `rank`, `legacy_item_id`, `title`, `ebay_url`, `total_eur`, `verdict`, `score`,
  `reasoning`, `attributes`.
- `verdict`: `kaufen` | `beobachten`; `score`: 0–100
- `headline`: ein kurzer Satz (max. ~60 Zeichen)
- `attributes`: 3–6 Eigenschaften, die für **dieses Produkt** über den Kauf entscheiden, wichtigste zuerst.
  `rating`: `good` | `ok` | `bad` | `neutral`. Die Oberfläche zeigt sie als farbige Chips bzw. Punkte.
- `risks`: max. 3 kurze Stichpunkte
- `preview_image` (optional): Dateiname aus `inbox/<datum>/<id>/`. Das Programm kopiert ihn als Vorschaubild,
  ohne Angabe das erste Bild.

### `gems/<datum>.md`

Je Suchauftrag eine Überschrift und die Rangliste: Link, Gesamtpreis, wichtigste Eigenschaften, 1–2 Sätze.

### `rejected/<datum>.json`

**Jeder** Kandidat, der nicht in `gems/` landet, auch die, die nur wegen der Höchstzahl rausfallen.
Abgelehnte Artikel werden nicht erneut vorgelegt, solange sich ihr Preis nicht ändert.

```json
{
  "date": "2026-11-25",
  "analyzed_at": "2026-11-25T18:12:40+01:00",
  "items": [
    {
      "legacy_item_id": "223344556677",
      "search_id": "extern_8tb",
      "title": "WD Elements 8TB …",
      "total_eur": 119.00,
      "category": "technik",
      "reason": "Screenshot zeigt 8 Pending Sectors.",
      "attributes": [{"label": "Pending", "value": "8", "rating": "bad"}]
    }
  ]
}
```

- Pflichtfelder: `legacy_item_id`, `search_id`, `title`, `total_eur`, `category`, `reason`
- `category`: `technik` | `fake` | `preis` | `zustand` | `verkaeufer` | `sonstiges`
