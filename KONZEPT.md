# RMV Echtzeit-Monitoring – Projektkonzept

Briefing für die Umsetzung in Claude Code. Diese Datei ins Projektverzeichnis legen
(oder als `CLAUDE.md` verwenden), zusammen mit `rmv_monitor_prototype.py`.

## Ziel

Automatisch prüfen, ob die **RMV-Auskunft (Web-App auf rmv.de)** für Abfahrten
**Echtzeitprognosen** anzeigt. Es geht um die Endkundensicht, also um das, was
der Fahrgast sieht, und nicht um die RBL-Rohdaten. Es soll erkannt werden:

- Linien oder Verkehrsunternehmen, die **dauerhaft** keine Prognosen liefern (fehlende Anbindung)
- **plötzliche Ausfälle** (eine Linie liefert normalerweise, dann über mehrere Messungen 0 %)
- auf Dauer die **Echtzeitquote** je Haltestelle, Linie und Betreiber im Zeitverlauf

## Erkenntnisse aus der manuellen Prüfung (16.12.2026)

URL-Schema der Abfahrtstafel: `https://www.rmv.de/auskunft/rmv/app/#!P|SQ!H|<HAFAS-ID>`

Darstellung je Abfahrt in der Web-App:
- **Erste Zeit (fett, schwarz)** = Sollzeit
- **Zweite Zeit darunter** = Prognose: **grün** = pünktlich, **rot** = verspätet
- **Keine zweite Zeit** = keine Echtzeit. Bestätigt am Beispiel Bus X34, Gießen Bahnhof, 10:33.
- Die Tafel mischt Abfahrten benachbarter Haltestellen hinein („Ab: Gießen Friedrichstraße“).
  Deshalb den tatsächlichen Abfahrtsort immer mitspeichern und Doppelzählungen vermeiden.
- Störungshinweise (z. B. „Umleitung …“, „Zusatzfahrten …“) gehören nicht zur Abfahrt
  und werden nicht als Zeiten ausgewertet.
- Standard-Voreinstellung „ohne ICE, EC/IC/IR“ beibehalten.
- **Noch offen:** Wie werden Ausfälle dargestellt? Bis das geklärt ist, Ausfälle getrennt
  zählen und nicht als „keine Echtzeit“ werten.

Stichproben:
- Frankfurt Hbf, 10:21–10:28: 12/12 mit Echtzeit
- Gießen Bahnhof, 10:23–10:39: 11/12 mit Echtzeit (Bus X34 ohne)

## Wichtige Rahmenbedingung

rmv.de blockt Zugriffe aus Rechenzentren und Cloud-Umgebungen (Timeout bzw. 403).
Das Monitoring muss daher **vom eigenen Server bzw. aus dem Firmennetz** laufen.
Zuerst mit dem Prototyp prüfen, ob der eigene Server durchgelassen wird.

## Datenerfassung

Der Prototyp nutzt Playwright (Headless Chromium) mit zwei Wegen:

1. **Netzwerk-Mitschnitt (bevorzugt):** Die Web-App lädt JSON vom HAFAS-Server
   (mgate, Methode `StationBoard`). Die relevanten Felder sind:
   `stbStop.dTimeS` (Soll), `stbStop.dTimeR` (Prognose, fehlt = keine Echtzeit),
   `stbStop.dCncl` (Ausfall), `prodL[].name` (Linie), `opL[].name` (Betreiber),
   `jnyL[].jid` (Fahrt-ID), `dirTxt` (Ziel), `locL[stbStop.locX]` (Abfahrtsort).
   Ob die RMV-Web-App genau so antwortet, ist **noch nicht verifiziert**. Das zeigt
   der erste Lauf mit `--debug` (`debug/*_net.json`).
2. **DOM-Fallback:** Auswertung des sichtbaren Texts (Sollzeit + optionale zweite Zeit).
   Er ist anfälliger für Layout-Änderungen.

Alternative oder Ergänzung: die offizielle **RMV Open Data API** (HAFAS ReST, `departureBoard`,
Feld `rtTime`) mit eigenem Zugangsschlüssel. Sie ist stabiler als die Website, prüft aber
nicht exakt die Endkundenoberfläche. Hier ggf. Nutzungsbedingungen und Kontingent beachten.

## Zielarchitektur (Vorschlag)

```
Scheduler (systemd-Timer, z. B. alle 5–10 min, nur Betriebszeit)
   └─ Collector (Playwright) ─→ SQLite/Postgres (Rohdaten je Abfahrt und Messung)
                                   ├─ Auswertung: Echtzeitquote je Haltestelle/Linie/Betreiber
                                   ├─ Alarmierung (Mail/Teams) nach Regeln
                                   └─ Dashboard (Streamlit)
```

Betrieb auf dem eigenen Server als systemd-Service, analog zur bestehenden
Streamlit-App „RBL Prognosedaten Auswertung“. Ob das Dashboard eine eigene App wird
oder eine Seite in der bestehenden App, ist noch zu entscheiden.

## Datenmodell (Rohdaten)

| Feld | Bedeutung |
|---|---|
| run_ts | Zeitpunkt der Messung |
| stop_id | abgefragte Haltestelle (HAFAS-ID) |
| from_stop | tatsächlicher Abfahrtsort („Ab: …“) |
| line, direction, operator | Linie, Ziel, Betreiber |
| planned, realtime | Soll- und Prognosezeit (realtime leer = keine Echtzeit) |
| cancelled | Ausfall |
| delay_min | Prognose minus Soll |
| source | `net` oder `dom` |
| trip_id | HAFAS-Fahrt-ID (für Deduplizierung über Messungen hinweg) |

## Kennzahlen & Alarmregeln (Startvorschlag)

- **Echtzeitquote** = Abfahrten mit Prognose / nicht ausgefallene Abfahrten,
  nur Abfahrten innerhalb der nächsten 30 Minuten (weiter entfernte Abfahrten
  haben oft noch keine Prognose)
- Je Fahrt den **besten Zustand** über alle Messungen werten (Prognose jemals vorhanden?),
  damit eine Fahrt nicht mehrfach zählt
- **Alarm „Ausfall“:** Linie/Betreiber mit sonst ≥ 80 % Quote fällt in N aufeinanderfolgenden
  Messungen auf 0 %
- **Alarm „Quote niedrig“:** Gesamtquote unter Schwelle (z. B. 85 %)
- **Hinweis „nie Echtzeit“:** Linie seit X Tagen ohne jede Prognose → Anbindung fehlt
- Optional: Prognose dauerhaft = Sollzeit (analog „Immer 0 Min.“-Check der RBL-Auswertung)

## Offene Fragen

- Haltestellenauswahl: Welche Knoten decken alle relevanten Betreiber und Linien ab?
- Takt und Betriebszeiten (nachts pausieren?)
- Alarmkanal: Mail, Teams, anderer?
- Eigene App oder Teil der bestehenden Streamlit-App?
- Darstellung von Ausfällen in der Web-App
- Nutzungsbedingungen von rmv.de zu automatisierten Abrufen prüfen

## Erste Schritte in Claude Code

1. Prototyp auf dem Server laufen lassen:
   `python rmv_monitor_prototype.py --stops 936433 --debug`
2. `debug/`-Dateien prüfen: Kommt JSON (`source=net`) oder nur DOM? Stimmen die Werte
   mit der Anzeige überein?
3. Parser anhand der echten Daten anpassen und Tests mit gespeicherten Antworten schreiben
4. Scheduler, Datenbank, Auswertung, Alarmierung, Dashboard
