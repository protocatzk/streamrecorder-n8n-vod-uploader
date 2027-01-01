# Changelog – RippersArchiv VOD-Suche (`topic-search`)

Alle wesentlichen Änderungen an der öffentlichen VOD-Suchseite.

## [2027-01-01] – Suche, Personalisierung, Ansichten & Performance

### Neu
- **Topic-Merge-Redirects (#18).** Zusammengeführte Topics (`topic_redirects` aus `state.db`) leiten alte Profil-/Topic-Links, OpenGraph-Vorschauen, RSS-Feeds (`/feed/<alt>.xml` → HTTP 301) und lokal gespeicherte Favoriten/Filter automatisch auf das neue Ziel-Topic um.
- **Plattform-Ausschluss.** Über `-platform:tiktok` in der Suche oder das `−`-Symbol neben einer Plattform in der Sidebar lassen sich Plattformen gezielt ausschließen (inkl. RSS, Export und Null-Treffer-Vorschlägen).
- **Gesehen-Status & Wiedergabeverlauf.** Geöffnete VODs werden lokal als gesehen markiert und lassen sich per `✓` umschalten. Der Filter **Nur ungesehene** blendet gesehene Treffer aus; in der **Merkliste** zeigt der Untertab **Zuletzt angesehen** den Verlauf.
- **„Neu“-Hinweis für gemerkte Streamer.** Favorisierte Streamer erhalten ein `Neu`-Badge, sobald neue VODs hinzugekommen sind.
- **Merkliste sichern & wiederherstellen.** Gemerkte VODs, Streamer, Filter, Wiedergabeverlauf und Einstellungen lassen sich als JSON-Backup exportieren und auf einem anderen Gerät wieder importieren.
- **Live-Aktualisierungshinweis.** Erkennt im Hintergrund neue Archiv-Revisionen über `/health` und blendet ein dezentes Aktualisieren-Banner ein.
- **Einklappbare Filtergruppen & Tastaturhilfe.** Gruppen in der Sidebar lassen sich dauerhaft ein- und ausklappen; das `?`-Popover zeigt nun auch die Tastaturkürzel (`/`, `j`, `k`, `Enter`, `Esc`).
- **Inline-Dialog für „Filter merken“ & Inline-Validierung.** Kein Browser-`prompt()` mehr beim Speichern von Filtern; umgekehrte Datums- oder Dauerbereiche bieten direkt einen 1-Klick-Button **Tauschen**.
- **Dynamische Trefferzahlen.** Die Filter zeigen, wie viele VODs zur jeweiligen Option passen, wenn alle anderen Filter aktiv bleiben.
- **Fehlertolerante Suche.** Bei Tippfehlern in Namen und Aliasen erscheinen gekennzeichnete ähnliche Treffer.
- **Mehrere Streamer.** Die Auswahl per Checkbox bleibt in geteilten Links, gespeicherten Filtern, RSS und Exporten erhalten.
- **Hilfe bei null Treffern.** Direkte Links entfernen gezielt die Filter, die Treffer verhindern. Die erwartete Trefferzahl steht am Link.
- **Verlauf und Einstellungen.** Das Uhrsymbol öffnet bis zu zehn lokale Suchbegriffe. Der Verlauf lässt sich löschen oder abschalten. Der Browser merkt sich Ansicht, Seitengröße und Sortierung.
- **Streamer-Profile.** Eigene Links führen zu Kennzahlen, Aliasen, klickbarer Plattformverteilung, Aufnahmekalender, Merken-/Kopieren-Aktionen, RSS und einem durchsuchbaren VOD-Archiv.

### Verbessert
- **Einheitliche Aktionen in allen Ansichten.** Auch Tabellen- und Kachelansicht bieten nun `✓` (Gesehen), `☆`/`★` (Merkliste), `🔗` (Link kopieren) und direkte Mehrteiler-Links (`T1`, `T2`, …).
- **Browser-Verlauf.** Tab-Wechsel, Filter und Seitenwechsel werden sauber in der Browser-History (`pushState`/`popstate`) unterstützt.
- **Performance & Caching.** Serverseitiger Snapshot-Cache für Statistik, Unmapped-Report und häufige `/api/vods`-Abfragen; Autocomplete im VOD-Tab nutzt vorhandene Facetten ohne zusätzlichen Request; `/search/health` ergänzt.
- **CI-Absicherung.** GitHub Actions führt nun zusätzlich `aiohttp`-HTTP-Routentests, `node --check` und die jsdom-UI-Interaktionstests aus.

### Behoben
- **Statistik → Streamer-Filter.** Die Top-Streamer-Tabelle gruppiert jetzt nach eindeutiger `streamer_id`, verlinkt direkt aufs Profil und setzt die korrekte Streamer-Auswahl in der Sidebar.
- **Filter kombinieren.** Suchoperatoren und Seitenfilter für Plattform, Quelle und Streamer gelten zusammen. Mehrere Plattformen innerhalb einer Auswahl bleiben Alternativen. Auch widersprüchliche Angaben zur Teilezahl liefern jetzt keine Treffer.
- **Volltextsuche.** Die Suche findet Titel aus laufenden Uploads und berücksichtigt auch Suchbegriffe und Aliase in anderen Schriftsystemen. Bei umbenannten Topics aktualisiert sich der dateibasierte Index auch ohne neue VODs.
- **Filteranzeige.** Die Trefferzahlen je Quelle berücksichtigen den ausgewählten Monat. Manuelle Zeiträume und die Streamer-Auswahl bleiben korrekt sichtbar. Reset leert auch das Suchfeld der Streamer-Liste.
- **Links.** Teilen, Filter-RSS und Exporte übernehmen den aktuellen Suchtext schon während der Eingabe. Die Linkvorschau zählt auch VODs, die über einen Streamer-Alias gefunden werden.

## [2026-12-30] – Gemeinsame Streamer- und Topic-Suche

### Neu
- **Gemeinsame Übersicht.** Der Tab **Streamer** enthält auch Telegram-Topics ohne VODs und Streamer ohne Topic. Die Karten zeigen Aliase, Plattformen, VOD-Anzahl, Gesamtdauer und Speichergröße. Je nach Verfügbarkeit führen Links zu den VODs, zum Telegram-Topic und zum RSS-Feed.
- **Erweiterte Merkliste.** Neben VODs lassen sich nun auch Streamer und benannte Filter lokal im Browser speichern.
- **Neue Filter.** Die VOD-Suche unterstützt Filter für Einzelvideos und Mehrteiler, VODs mit oder ohne Topic sowie Mindest- und Höchstdauer in Minuten. Die Schnellauswahl für den Zeitraum enthält jetzt **Heute**.

### Verbessert
- **Navigation.** Die vier Tabs **VODs**, **Streamer**, **Merkliste** und **Statistik** ersetzen die bisherigen acht Tabs. **Neueste** ist jetzt eine Sortieroption. **Mehrteiler** und **Ohne Topic** stehen als VOD-Filter zur Verfügung.
- **Suchvorschläge.** Die Suche gruppiert Vorschläge nach Streamern, Aliasen und einzelnen VODs. Auch der Suchoperator `streamer:` berücksichtigt Aliase.
- **Direktlinks und Exporte.** Die neuen Filter gelten auch für geteilte Links, RSS-Feeds sowie CSV- und JSON-Exporte. Bestehende Links zu früheren Tabs öffnen die entsprechende Ansicht mit den passenden Filtern oder der bisherigen Sortierung.

### Behoben
- **Gleichnamige Topics.** Die Übersicht unterscheidet Topics anhand ihrer Telegram-ID. Topics mit identischem Anzeigenamen behalten dadurch eigene Karten, VOD-Zahlen und Links.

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
