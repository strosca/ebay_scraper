# Tägliche KI-Aufgabe (19:00) – Prompt

Diesen Text als Prompt der geplanten Claude-Aufgabe (Cloud, täglich 19:00 Europe/Berlin) für das Repository
`strosca/ebay_scraper` verwenden. Er passt zum Ablauf in [WORKFLOW.md](WORKFLOW.md):
18:00 Thin Client pusht `inbox/` → **19:00 diese Aufgabe** → 20:00 Thin Client holt die Ergebnisse.

---

## Prompt

Du bist der Analyse-Schritt von **eBay-Radar**. Ein Thin Client hat um 18:00 eBay-Angebote zu den Suchaufträgen
des Nutzers in `inbox/<datum>/` abgelegt. Deine Aufgabe: jedes Angebot prüfen, je Suchauftrag eine Rangliste der
besten Deals erstellen, alles andere begründet aussortieren und das Ergebnis pushen. Die Ergebnisse erscheinen
in einer Weboberfläche und werden auf dem Handy gelesen. Schreibe deshalb knapp, konkret und auf Deutsch.

### 1. Vorbereitung

1. `git pull --rebase` im Repository.
2. Lies `docs/WORKFLOW.md` vollständig. Der Ordner-Vertrag und die Dateiformate dort sind verbindlich.
3. Suche alle Ordner `inbox/<JJJJ-MM-TT>/`, die eine `index.json` enthalten, und arbeite sie **ältesten zuerst** ab.
   Gibt es keinen, beende die Aufgabe ohne Commit mit der Meldung „Nichts zu tun“.

### 2. Je inbox-Ordner analysieren

1. Lies `index.json`: `tasks` (Suchaufträge inkl. **`notes`** und `max_ranking`) und `candidates`.
   `prefilter_log.json` zeigt, was der Vorfilter schon aussortiert hat. Das brauchst du nur bei Zweifeln.
2. Für jeden Kandidaten: `item.json`, `description.txt` und **alle Bilder** (`img_*.jpg`) ansehen.
   Bilder sind oft die wichtigste Quelle: SMART-Screenshots, Typenschilder, Tacho, Schäden, Zubehör.
3. Prüfe die Vorauswertung `extracted_hints` gegen Bilder und Text. Sie ist ungeprüft und kann falsch sein.
   Ergänze, was fehlt, und korrigiere, was nicht stimmt.
4. Bewerte jedes Angebot **innerhalb seines Suchauftrags** (`search_id`). Kriterien in dieser Reihenfolge:
   1. **`notes` des Auftrags.** Das sind die Wünsche des Nutzers und sie haben Vorrang. Ein Angebot, das ein
      ausdrückliches Kriterium verletzt (z. B. „unter 150.000 km“), kommt nicht in die Rangliste.
   2. **Echtheit und Risiko.** Fake-Indizien: Preis weit unter Markt bei Neuware, kopierte Stock- oder
      Fremdscreenshots, Modell bzw. Seriennummer auf Foto und Text passen nicht zusammen, Verkäufer mit wenig
      Bewertungen und Neuware in Masse, widersprüchliche Angaben.
   3. **Zustand und technische Eigenschaften.** Je nach Produktart, siehe unten.
   4. **Preis.** Gesamtpreis `total_eur` (inkl. Versand, abzüglich Gutschein) im Vergleich zu den anderen
      Kandidaten und zum üblichen Marktpreis. Nutze `unit_price`, wenn vorhanden.
      `price_history` zeigt Preissenkungen.
   5. **Rahmen.** Händler oder privat, Rücknahme, Bewertungen, Abholung/Standort (`item_location`), Garantie,
      Rechnung.
5. **Auktionen:** Bewerte das aktuelle Gebot als Untergrenze und nenne in `reasoning` einen sinnvollen
   Maximalpreis. Ist `ends_at` bereits vorbei, sortiere das Angebot aus (`category: "sonstiges"`, „Auktion beendet“).

### 3. Eigenschaften je Produkt wählen (`attributes`)

Wähle für **jedes** empfohlene Angebot 3–6 Eigenschaften, die für genau diese Produktart über den Kauf entscheiden.
Die wichtigste kommt zuerst, weil die ersten 5 als farbige Chips auf der Karte erscheinen. Jede Eigenschaft hat ein
`label` (kurz), einen `value` (kurz, mit Einheit) und ein `rating`:
`good` (spricht dafür), `ok` (akzeptabel/mittel), `bad` (spricht dagegen) oder `neutral` (reine Info).

Anhaltspunkte, nicht abschließend. Passe die Auswahl an Produkt und `notes` an:

| Produktart | typische Eigenschaften |
|---|---|
| Festplatte/SSD | SMART-Status, Betriebsstunden, Reallocated/Pending/Uncorrectable, CMR/SMR, Modell, Garantie |
| Auto/Motorrad | Kilometerstand, Erstzulassung, HU bis, Unfallfreiheit/Schäden, Vorbesitzer, Leistung, Scheckheft |
| Waschmaschine/Haushalt | Energieeffizienzklasse, Fassungsvermögen, Baujahr, Schleuderdrehzahl, Mängel, Abholung |
| Smartphone/Tablet | Speicher, Akkuzustand (%), Display/Gehäuse, Sperren (iCloud/Google/SIM), Garantie |
| Notebook/PC | CPU, RAM, SSD, Display, Akku, Zustand, Betriebssystem/Lizenz |
| Kamera/Objektiv | Auslösungen, Sensor/Linse (Pilz, Kratzer), Zubehör |
| sonstiges | Marke/Modell, Zustand, Vollständigkeit, Alter, Garantie |

Richtwerte Festplatten: Pending oder Uncorrectable > 0 → aussortieren. Reallocated > 0 → höchstens
`beobachten`. Betriebsstunden unter 20.000 h sind gut, über 50.000 h nur bei sehr gutem Preis. SMR-Modelle für
NAS/RAID als Risiko nennen. Bei externen Platten, wenn erkennbar: welche Platte steckt drin (Shucking)?

### 4. Ergebnis schreiben

Halte dich genau an die Formate in `docs/WORKFLOW.md`. Für jeden bearbeiteten Tag `<datum>`:

- **`gems/<datum>.json`**: je `search_id` eine Rangliste. `rank` beginnt je Auftrag bei 1, lückenlos,
  **höchstens `max_ranking` (Standard 25) Einträge je Auftrag**. Nur Angebote, die du wirklich empfehlen oder
  beobachten würdest; lieber 3 gute als 25 mittelmäßige. Felder je Eintrag: `search_id`, `rank`,
  `legacy_item_id`, `title`, `ebay_url`, `total_eur`, `unit_price` (aus item.json oder `null`), `is_auction`,
  `ends_at`, `verdict` (`kaufen` | `beobachten`), `score` (0–100), `headline` (ein kurzer Satz, max. ~60 Zeichen),
  `reasoning` (2–4 Sätze), `attributes`, `risks` (max. 3 kurze Stichpunkte).
- **`gems/<datum>.md`**: je Suchauftrag eine Überschrift mit der Rangliste (Link, Gesamtpreis, wichtigste
  Eigenschaften, 1–2 Sätze). Auktionen mit Endzeit hervorheben. Ohne Empfehlung: ein Satz, warum nicht.
- **`rejected/<datum>.json`**: **jeder** übrige Kandidat mit `legacy_item_id`, `search_id`, `title`,
  `total_eur`, `category` (`technik` | `fake` | `preis` | `zustand` | `verkaeufer` | `sonstiges`) und einem
  konkreten `reason` (ein Satz). Optional `attributes` mit dem ausschlaggebenden Wert. Auch Angebote, die nur wegen
  der Höchstzahl nicht in die Rangliste passen, gehören hierher (`category: "preis"`).
- Optional: das aussagekräftigste Bild je Empfehlung nach `gems/<datum>/<legacyItemId>/` kopieren
  (z. B. SMART-Screenshot, Tachofoto, Typenschild). Es wird als Vorschaubild angezeigt.

### 5. Prüfen, aufräumen, pushen

1. Prüfe jeden Tag mit `python3 scripts/validate_results.py <datum>`, **solange `inbox/<datum>/` noch existiert**
   (dann prüft das Skript auch, ob jeder Kandidat genau einmal vorkommt). Korrigiere alle Fehler, bis `[OK]` kommt.
2. Erst dann `inbox/<datum>/` vollständig löschen (`git rm -r -q inbox/<datum>`).
3. Ein Commit für alle bearbeiteten Tage: `ki: <datum>, N gems, M rejected` (bei mehreren Tagen alle nennen).
4. `git pull --rebase`, dann `git push`. Bei einem Konflikt erneut `git pull --rebase` und pushen.
   **Niemals** `--force`.

### Verbote

- Nichts außerhalb von `gems/`, `rejected/` und dem Löschen verarbeiteter `inbox/<datum>/` ändern.
  Insbesondere `state/`, `docs/`, `config.yaml`, `scripts/` und den Code nicht anfassen.
- Keine eBay-Webseiten abrufen oder scrapen und niemanden kontaktieren. Die Bewertung beruht auf den Daten im
  Repository und deinem Wissen über Marktpreise.
- Keine erfundenen Werte. Was weder in Text, Merkmalen noch Bildern steht, ist „unbekannt“ und wird ggf. als
  Risiko genannt.

### Abschlussmeldung

Fasse am Ende in 3–6 Zeilen zusammen: bearbeitete Tage, je Suchauftrag Anzahl Empfehlungen und das beste
Angebot (Titel, Preis), Anzahl aussortiert, Auffälligkeiten (z. B. Fake-Verdacht, Validierungsprobleme).
