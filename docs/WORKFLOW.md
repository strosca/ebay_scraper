# Workflow & Ordner-Vertrag (eBay-Radar)

Dieses Dokument ist verbindlich für **beide** Beteiligten:

- den **Thin Client** (dieses Python-Tool, läuft per Cron) und
- die **Cloud-KI** (Claude), die die Rohdaten analysiert. Ihr täglicher Auftrag steht in
  [KI_AUFGABE.md](KI_AUFGABE.md).

Wer sich an den Vertrag hält, erzeugt keine Merge-Konflikte.

Das Tool ist **nicht auf ein Produkt festgelegt**: Jeder Suchauftrag kann eine beliebige eBay-Kategorie
betreffen (Festplatten, Waschmaschinen, Autos, Smartphones …).

## Zeitplan (Europe/Berlin)

| Uhrzeit | Wer         | Was                                                                     |
|---------|-------------|-------------------------------------------------------------------------|
| 18:00   | Thin Client | `fetch`: Angebote holen → `inbox/<datum>/` + `state/` → commit + push    |
| 19:00   | Cloud-KI    | `inbox/` analysieren → `gems/` + `rejected/` schreiben, `inbox/<datum>/` löschen → commit + push |
| 20:00   | Thin Client | `pull`: Ergebnisse holen und im Log zusammenfassen                       |

## Ordner-Vertrag

| Ordner       | Thin Client                                  | Cloud-KI                                        |
|--------------|----------------------------------------------|-------------------------------------------------|
| `inbox/`     | **schreibt** neue `inbox/<datum>/`; löscht `inbox/<datum>/` älter als 3 Tage | **liest**; löscht verarbeitete `inbox/<datum>/` komplett |
| `state/`     | **schreibt** (`seen.json`, `tasks.json`)      | **nicht anfassen** (nur lesen)                  |
| `gems/`      | liest; löscht nur **Bilder** älter als 14 Tage | **schreibt**                                   |
| `rejected/`  | liest; löscht nur **Bilder** älter als 14 Tage | **schreibt**                                   |
| `docs/`, Code, `config.yaml` | –                            | **nicht anfassen**                              |

Regeln für die KI:

1. Nur in `gems/` und `rejected/` schreiben. Einzige Löschung: verarbeitete `inbox/<datum>/`-Ordner.
2. Einen `inbox/<datum>/`-Ordner nur löschen, wenn **jeder** Kandidat darin entweder in `gems/<datum>.json` oder in
   `rejected/<datum>.json` steht.
3. Ergebnis-Dateien tragen das Datum des **inbox-Ordners**, nicht das Datum der Analyse.
4. Bestehende Dateien in `gems/` und `rejected/` nicht umschreiben, außer der eigenen Datei vom selben Datum.
5. Ein Commit pro Lauf, Nachricht: `ki: <datum>, N gems, M rejected`.
6. Vor dem Push `git pull --rebase`.

## Suchaufträge

Die Suchaufträge werden in der Weboberfläche gepflegt und liegen in `state/tasks.json`
(Startwerte: `searches` in `config.yaml`). Jeder Auftrag hat eine `id` (z. B. `intern_4tb`,
`waschmaschine`), die in allen Dateien als `search_id` auftaucht. Alle Aufträge eines Laufs stehen
auch in `inbox/<datum>/index.json` unter `tasks`:

| Feld | Bedeutung |
|---|---|
| `label` | Anzeigename |
| `queries` | Suchbegriffe |
| `category_ids` / `category_names` | eBay-Kategorien (leer = alle) |
| `profile` / `profile_label` | Filterprofil des Vorfilters (z. B. `allgemein`, `festplatten`) |
| `price_min_eur` / `price_max_eur` | Preisspanne (Artikelpreis) |
| `conditions`, `buying_options` | Zustände / Sofort-Kaufen, Auktionen |
| `ends_on` | letzter Suchtag (abgelaufene Aufträge laufen nicht mehr) |
| **`notes`** | **Wünsche des Nutzers für die Analyse** (z. B. „unter 150.000 km, unfallfrei“) – haben Vorrang |
| `max_ranking` | höchstens so viele Empfehlungen je Auftrag (Standard 25) |

## Eingabe: `inbox/<YYYY-MM-DD>/`

```
inbox/2026-11-25/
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
| `is_auction`, `bid_count`, `ends_at` | Auktion, Gebote, Ende (ISO 8601, UTC)                |
| `seller`           | `{username, feedback_score, feedback_percentage, account_type}`        |
| `seller_type`      | `BUSINESS` / `INDIVIDUAL` / `null`                                     |
| `returns_accepted`, `return_period` | Rücknahme                                             |
| `item_location`    | Artikelstandort (für Abholung relevant)                                |
| `first_seen`, `price_history` | erstes Auftauchen, Preisverlauf `[{date, total_eur}]`       |
| `ebay_url`         | Link zum Angebot                                                       |
| `aspects`          | **alle** Artikelmerkmale von eBay (Marke, Modell, Kilometerstand, Energieeffizienzklasse …) |
| `extracted_hints`  | Vorauswertung, siehe unten                                             |
| `images`, `image_urls` | lokale Bilddateien bzw. eBay-Originale                             |
| `raw`              | vollständige getItem-Antwort von eBay                                  |

### `extracted_hints` – Vorauswertung je Produktart

Der Thin Client erkennt die Produktart grob aus Kategorie, Merkmalen und Text und liest dazu
passende Werte aus. Das sind **ungeprüfte Treffer**. Die KI prüft sie gegen Bilder und Text und darf
eigene, andere Eigenschaften wählen.

```json
{
  "kinds": ["festplatte"],
  "fields": [
    {"key": "power_on_hours", "label": "Betriebsstunden", "value": 12345, "display": "12.345 h",
     "source": "beschreibung", "flag": null},
    {"key": "pending_sectors", "label": "Pending", "value": 2, "display": "2", "source": "beschreibung", "flag": "bad"}
  ]
}
```

| Produktart (`kinds`) | typische `key`s |
|---|---|
| immer | `brand`, `model`, `mpn`, `year`, `warranty`, `invoice`, `original_packaging` |
| `festplatte` | `capacity_tb`, `power_on_hours`, `power_cycles`, `reallocated_sectors`, `pending_sectors`, `uncorrectable_sectors`, `bad_sectors`, `model_number`, `recording` |
| `fahrzeug` | `mileage_km`, `first_registration`, `inspection_until`, `power`, `fuel`, `transmission`, `owners`, `accident_free`, `accident_damage` |
| `haushaltsgeraet` | `energy_class`, `capacity`, `spin_rpm` |

`flag`: `"bad"` = offensichtliches Warnsignal, `"warn"` = Hinweis (z. B. SMR), sonst `null`.

## Ausgabe der KI

### `gems/<datum>.json` (Pflicht, maschinenlesbar)

**Eine Rangliste pro Suchauftrag**: `rank` beginnt je `search_id` bei 1, höchstens `max_ranking`
(Standard 25) Einträge je Auftrag. Produkte verschiedener Aufträge werden nicht gegeneinander gerankt.

```json
{
  "date": "2026-11-25",
  "analyzed_at": "2026-11-25T19:07:12+01:00",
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
        {"label": "SMART", "value": "gut", "rating": "good", "note": "Screenshot geprüft, Seriennummer passt"},
        {"label": "Betriebsstunden", "value": "18.234 h", "rating": "good"},
        {"label": "Aufzeichnung", "value": "CMR", "rating": "good"},
        {"label": "Modell", "value": "ST4000VN008", "rating": "neutral"}
      ],
      "risks": ["Privatverkauf, keine Rücknahme"]
    }
  ]
}
```

- Pflichtfelder: `search_id`, `rank`, `legacy_item_id`, `title`, `ebay_url`, `total_eur`, `verdict`, `score`,
  `reasoning`, `attributes`.
- `verdict`: `kaufen` | `beobachten`
- `score`: 0–100 (Gesamteindruck innerhalb des Auftrags)
- `headline`: ein kurzer Satz (max. ~60 Zeichen), wird unter dem Titel angezeigt.
- `unit_price`: aus `item.json` übernehmen, falls vorhanden, oder selbst sinnvoll bilden
  (z. B. `€/TB`, `€/GB`, `€/kg`). Sonst `null`.
- **`attributes`**: die 3–6 Eigenschaften, die für **dieses Produkt** über den Kauf entscheiden, wichtigste
  zuerst. Die KI wählt sie selbst passend zur Produktart und zu den `notes` des Auftrags:
  - Festplatte: SMART, Betriebsstunden, Sektorwerte, CMR/SMR, Modell
  - Auto: Kilometerstand, Erstzulassung, HU, Unfallfreiheit, Vorbesitzer
  - Waschmaschine: Effizienzklasse, Fassungsvermögen, Baujahr, Schleuderdrehzahl
  - Smartphone: Speicher, Akkuzustand, Displayzustand, Sperren (iCloud/SIM)

  `value` ist kurz und anzeigefertig (mit Einheit). `rating`: `good` | `ok` | `bad` | `neutral`. Bei `neutral`
  ist der Wert nur eine Info und keine Bewertung. `note` ist optional.
  Die Weboberfläche zeigt die ersten 5 als farbige Chips (grün/gelb/rot), alle in der Detailansicht.
- `risks`: kurze Stichpunkte (max. 3), werden als Warnhinweise angezeigt.

### `gems/<datum>.md` (Pflicht, für Menschen)

Je Suchauftrag eine Überschrift und die Rangliste: Link, Gesamtpreis, ggf. Preis je Einheit, wichtigste
Eigenschaften, 1–2 Sätze Begründung. Auktionen mit Endzeit hervorheben. Gibt es für einen Auftrag keine
Empfehlung, steht das in einem Satz darunter.

### `gems/<datum>/<legacyItemId>/` (optional)

Für Empfehlungen relevante Bilder (z. B. SMART-Screenshot, Tachofoto, Typenschild) aus der inbox hierher
kopieren. Das erste Bild wird in der Weboberfläche als Vorschaubild genutzt. Bilder werden nach 14 Tagen vom
Thin Client gelöscht, JSON/Markdown bleiben.

### `rejected/<datum>.json` (Pflicht)

**Jeder** Kandidat aus `inbox/<datum>/index.json`, der nicht in `gems/` landet, steht hier. Auch die, die
nur wegen der 25er-Grenze rausfallen (`category: "preis"`, Grund „nicht unter den besten 25“).
Der Thin Client nutzt `legacy_item_id`, um abgelehnte Artikel nicht erneut vorzulegen, solange sich der Preis
nicht ändert.

```json
{
  "date": "2026-11-25",
  "analyzed_at": "2026-11-25T19:07:12+01:00",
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

- Pflichtfelder: `legacy_item_id`, `search_id`, `title`, `total_eur`, `category`, `reason`.
- `category`: `technik` | `fake` | `preis` | `zustand` | `verkaeufer` | `sonstiges`
- `attributes` optional (gleiches Format wie oben), z. B. der ausschlaggebende Wert.

Optional: `rejected/<datum>/<legacyItemId>/` mit Belegbildern (gleiche 14-Tage-Regel).
