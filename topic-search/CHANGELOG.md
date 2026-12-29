# Changelog – RippersArchiv VOD-Suche (`topic-search`)

Alle wesentlichen Änderungen an der öffentlichen VOD-Suchseite.

## [2026-12-30] – Gemeinsame Streamer- und Topic-Suche

- Vier Ansichten bündeln VODs, Streamer, Merkliste und Statistik. Alte Links für Topics, Neueste, Mehrteiler und Ohne Topic bleiben nutzbar.
- Die Streamer-Karten zeigen auch leere Topics, Aliase, Gesamtdauer und Links zu Telegram und RSS. Die Suche schlägt Streamer, Aliase und einzelne VODs vor.
- Teile, Topic-Zuordnung und Minutengrenzen gelten auch für Filter-RSS und CSV-/JSON-Exporte.
- Die Merkliste speichert VODs, Streamer und benannte Filter lokal im Browser.

## [2026-12-29] – Suche, Merkliste, Teilen & Performance

### Neu
- **Live-Autocomplete:** Beim Tippen in der Suchleiste werden ab 2 Zeichen direkt passende Streamer vorgeschlagen (per Klick oder Pfeiltasten + Enter auswählbar).
- **Such-Operatoren-Hilfe (`?`-Button):** Interaktives Popover neben der Suchleiste mit anklickbaren Beispielen für `streamer:`, `platform:`, `"Phrase"`, `-wort` und `parts>1`.
- **Merkliste / Favoriten:** VODs lassen sich per `★`-Button lokal im Browser speichern (`localStorage`, ohne Login) und über den neuen Tab **Merkliste** durchsuchen.
- **Teilen & Direktlinks:** Neuer **Teilen**-Button in der Toolbar kopiert die aktuelle Filter-URL; jede VOD-Karte hat zusätzlich einen eigenen Link-Kopieren-Button (`🔗`) mit Toast-Feedback.
- **Dynamische Link-Vorschau (OpenGraph):** Geteilte Links mit `?streamer=…`, `?topic_id=…` oder `?q=…` erzeugen automatisch passende Vorschautitel und -beschreibungen (inkl. VOD-Anzahl) für Telegram/Discord.
- **Nummerierte Pagination & Seitengröße:** Direkte Seitensprünge (`1 … 4 5 6 … 20`) sowie wählbare Trefferzahl pro Seite (`30 / 60 / 100`).
- **Durchsuchbares Streamer-Dropdown:** Filterfeld direkt über der Streamer-Auswahl in der Sidebar.
- **Mobile Filter-Drawer & Skeleton-Loader:** Abgedunkelter Hintergrund + `Fertig ×`-Button auf Mobilgeräten sowie dezente Lade-Platzhalter beim Filtern.

### Verbessert
- **Schnellere & sparsamere API:** Schwache `ETag`-Header (`304 Not Modified`) gekoppelt an den SQLite-Revisionszähler (`search_rev`) sowie automatische `gzip`-Kompression für große JSON-Antworten.
- **Weniger Reload-Last:** `topic-search` überspringt volle SQLite-Reloads bei nicht-suchrelevanten Schreibvorgängen (z. B. Dashboard-Sessions oder RSS-Polls) und cached die gerenderte `index.html`.
- **Sauberes Frontend-Bundle:** Monolithische `index.html` in separate `index.html`, `styles.css` und `app.js` getrennt.
- **Sicherheit:** Security-Header (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`) und Rate-Limit auf `/api/export` (20/min pro IP).

### Behoben
- **Treffer-Highlighting:** Operator-Präfixe (`streamer:`, `platform:`, `parts>1`, `-wort`) werden im Ergebnistext nicht mehr fälschlich gelb markiert.

---

## [2026-12-21] – Streamer-Übersicht, Social Preview & Sortierung

### Neu
- **Streamer-Tab:** Eigene Übersicht aller getrackten Streamer inkl. VOD-Anzahl, Volumen, Plattformen und Sortierung (VODs, Zuletzt aktiv, Volumen, Name A–Z) – auch für Topics ohne bisherige VODs.
- **Social Preview:** OpenGraph-/Twitter-Vorschaubild (`/share.png`) mit konfigurierbarer `PUBLIC_SEARCH_URL`.
- **Auto-Indexierung manueller Uploads:** Manuell ins Telegram-Forum hochgeladene Videos erscheinen automatisch mit `Manuell`-Filter in der Suche.

### Verbessert
- **Upload-/Abschluss-Sortierung:** Neue Sortieroption *Neuester Upload/Abschluss* sowie Anzeige von Aufnahme- und Upload-Datum.

---

## [2026-12-20] – Archiv-Explorer, Query-Operatoren & FTS5

### Neu
- **SQLite FTS5-Volltextsuche** (Read-Only auf gemeinsamer `state.db`) inkl. Query-Operatoren (`"Phrase"`, `-wort`, `streamer:`, `platform:`, `parts>1`).
- **Facetten-Explorer:** Filter nach Plattform, Streamer, Quelle (`SR`, `RSS`, `Legacy`, `Manuell`), Zeitraum (Aufnahme vs. Upload), Dauer, Größe und Mehrteilern inkl. Monats-Histogramm und Spotlight-Karte.
- **Ansichten & Tastatursteuerung:** Liste, Tabelle und Kacheln sowie Shortcuts (`/`, `j`/`k`, `Enter`, `Esc`).
- **Exports & RSS-Feeds:** CSV-/JSON-Export, gefilterter RSS-Feed (`/feed/filter.xml`), Neueste-Feed (`/feed/recent.xml`) und Topic-Feeds (`/feed/{topic_id}.xml`).
- **Statistik- & Ohne-Topic-Ansichten:** Archiv-Kennzahlen, Plattform-/Quellen-Verteilung, Top-Streamer und Übersicht ungemappter VODs.
- **Klickbare Topic-Badges & echte Telegram-Topic-Titel** (`topic_meta`).
