# Lessons Learned – warum die Vorlage so gebaut ist

Kurzfassung aus früheren Projekten. Jede Zeile: was passiert ist → was daraus folgt.
Neue Erkenntnisse am Projektende unten ergänzen (Datum, Projekt, Lehre).

## Die 5 wichtigsten
1. **Erst reden, dann umsetzen; Commit nur nach Freigabe.** Die fachliche Kontrolle bleibt beim Auftraggeber.
2. **Sicherheitsnetz vor jedem Umbau.** Snapshots und Byte-Vergleich haben jeden Umbaufehler vor der Auslieferung gefunden.
3. **Tests unter Produktionsbedingungen.** Lokal als Administrator grün, auf dem Server als Dienst-Benutzer rot
   (Test las eine geschützte Datei). Das Update wurde nur dank automatischem Rücksprung nicht zum Ausfall.
4. **Update nur mit Prüfung und automatischem Rücksprung.** Ein gescheitertes Update ließ die App ungestört weiterlaufen.
5. **Sicherung erst gut, wenn die Wiederherstellung geprobt ist.** Die erste Anleitung hätte Geheimnisse in den
   Programmordner gelegt.

## Was zu spät kam (deshalb jetzt im Projektstart)
- HTTPS und eigene Benutzerkonten: lange offen, später schwer nachzurüsten.
- Typprüfung, Lock-Datei, einheitliche Namenssprache: nachträglich viel Aufräumarbeit.
- Automatische Sicherung und Benachrichtigung: erst spät eingerichtet.
- Code-Stil/Formatierer: die spätere Umformatierung änderte fast jede Zeile in 96 Dateien.

## Pannen und Lehren
| Panne | Ursache | Lehre |
|---|---|---|
| Update scheiterte an 3 Tests | Test las Datei, die nur root lesen darf | Systempfade per Umgebungsvariable umlenkbar; Server-Lage im Test nachstellen |
| Datei beim Umbau zerstört | Skript nutzte veraltete Zeilennummern | Positionen immer neu per Muster/Syntaxbaum suchen |
| Vergleich „gleich“ trotz fehlender Dateien | alte Ausgaben im Zielordner | Ausgabeordner vor jedem Lauf leeren |
| Umbenennung brach anderes Modul | globales Suchen-und-Ersetzen | gezielt ersetzen, danach alle Tests |
| Herausgelöste Funktion griff auf spätere Variablen zu | Abhängigkeiten übersehen | Linter; Werte explizit übergeben |
| Zahlen falsch formatiert | Komma-Ersetzung traf auch den Satz | eigene Formatierungsfunktion |
| Verbotene Funktion benutzt | Regel nur im Kopf | Projektregeln als Test |
| Doppelte Überschrift, abgeschnittene Legende | Tests sehen das nicht | Screenshots im Browser |
| „Ein Commit“ statt „zwei Commits“ | abgekürzte Antwort | Verständnis zurückspiegeln |
| Testserver zeigte alten Stand | Code nicht neu geladen | Testserver nach Änderungen neu starten |

## Neue Erkenntnisse
<!-- Datum · Projekt · Lehre -->
- 2026-12-16 · RMV-Monitor · Das Muster `daten/` aus der Vorlagen-`.gitignore` schloss auch `tests/daten/` aus; lokal grün, CI rot. → Ignore-Muster für Laufzeitordner auf den Hauptordner beschränken (`/daten/`) und die Prüfung vor dem Push in einem sauberen Klon laufen lassen. Auch in der Vorlage ändern.
