# Hilfe: Kennzahlen und Alarme

## Was gemessen wird
Der Collector öffnet im festen Takt die Abfahrtstafel jeder konfigurierten Haltestelle in der RMV-Web-App –
genau wie ein Fahrgast – und speichert jede angezeigte Abfahrt: Sollzeit, Prognose (falls vorhanden), Linie,
Ziel, Betreiber, tatsächlicher Abfahrtsort („Ab: …“) und Ausfall-Kennzeichen.

## Echtzeitquote
**Fahrten mit Prognose ÷ nicht ausgefallene Fahrten.**
- Nur Abfahrten in den nächsten 30 Minuten nach einer Messung zählen (weiter entfernte haben oft noch keine Prognose;
  einstellbar: `metrics.horizon_min`).
- Jede Fahrt zählt **einmal**, mit ihrem **besten Zustand** über alle Messungen: hatte sie irgendwann eine Prognose,
  zählt sie „mit Echtzeit“.
- Dieselbe Fahrt, die an mehreren abgefragten Haltestellen auftaucht (Tafel mischt Nachbarhaltestellen hinein),
  zählt je tatsächlichem Abfahrtsort nur einmal.
- Ausfälle werden getrennt gezählt und **nicht** als „ohne Echtzeit“ gewertet.

## Alarme (per Mail; Schwellen in `/etc/rmv-monitor/monitor.toml`, Abschnitt `[alerts]`)
| Alarm | Bedeutung |
|---|---|
| Erfassung gestört | Eine Haltestelle ließ sich N-mal in Folge nicht abrufen (z. B. rmv.de blockt, Layout geändert) |
| Keine Echtzeit an Haltestelle | 3 Messungen in Folge Abfahrten auf der Tafel, aber **keine einzige** Prognose (ganze Tafel; fehlgeschlagene Messungen zählen nicht) |
| Keine Echtzeit an allen Haltestellen | Sammelmeldung, wenn das an allen (mind. 2) Haltestellen gleichzeitig zutrifft – Echtzeitsystem im Hintergrund prüfen |
| Ausfall Echtzeit | Linie/Betreiber mit sonst ≥ 80 % Quote hat in N Messungen in Folge keine Prognose |
| Quote niedrig | Gesamtquote der letzten 60 min unter einer Schwelle – **standardmäßig aus** (`low_quote_threshold = 0`) |
| Nie Echtzeit | Linie seit 3 Tagen ohne jede Prognose – Anbindung fehlt vermutlich |
| Prognose immer = Soll | Alle Prognosen einer Linie haben 0 min Abweichung – Verdacht auf Pseudo-Echtzeit |

Jeder Alarm wird einmal gemeldet, nach 24 h erinnert und als „behoben“ gemeldet, sobald er nicht mehr zutrifft.

## Dashboard
Oben die **Ampel je Haltestelle** nach der letzten Messung: 🟢 mindestens eine Prognose auf der Tafel,
🔴 Abfahrten, aber keine einzige Prognose, ⚪ keine Aussage (Messung gestört, nur Ausfälle, noch keine Messung).
Zeitraum und abgefragte Haltestellen links wählen. Tabellen sind nach Quote sortiert, schlechteste zuerst.
„Messungen 24 h“ zeigt, ob der Abruf funktioniert (Quelle `net` = HAFAS-Daten, `dom` = Textauswertung).
