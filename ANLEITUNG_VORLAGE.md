# So benutzt du diese Projektvorlage

Die Vorlage ist für jede Technik gedacht. Sie enthält die Regeln und einen festen Startablauf; die passenden
Werkzeuge richtet Claude im jeweiligen Projekt ein.

## Einmalig: Vorlage bei GitHub anlegen
1. Auf GitHub ein neues Repository anlegen, z. B. `projekt-vorlage` (privat).
2. Den Inhalt dieser ZIP-Datei hochladen: **Add file › Upload files**, alle Dateien und Ordner hineinziehen
   (auch `.github`, `.gitignore`, `.env.beispiel` – versteckte Dateien ggf. im Dateimanager einblenden).
3. Im Repository unter **Settings › General** das Häkchen **Template repository** setzen.

## Für jedes neue Projekt
1. In der Vorlage auf **Use this template › Create a new repository** klicken, Namen vergeben.
2. Eine neue Claude-Code-Sitzung mit diesem neuen Repository starten.
3. Schreiben: **„Neues Projekt, führe den Projektstart durch.“**
4. Claude stellt die Fragen aus `PROJEKTSTART.md` (Zweck, Nutzer, Daten, Ort, Technik), macht Vorschläge und
   richtet nach deiner Freigabe Grundgerüst, Prüfung, Sicherheit und Betrieb ein.
5. Erst nach der **Abnahme** (Schritt 6) beginnt die erste Fachfunktion.

## Was die Dateien tun
| Datei | Zweck |
|---|---|
| `CLAUDE.md` | Regeln für die Zusammenarbeit; Claude liest sie bei jeder Sitzung automatisch. Unten wird „Dieses Projekt“ ausgefüllt. |
| `PROJEKTSTART.md` | Fester Startablauf mit Checklisten bis zur Abnahme |
| `LESSONS_LEARNED.md` | Warum die Regeln so sind; am Projektende Neues ergänzen |
| `README.md` | Gerüst für die Projektbeschreibung |
| `docs/betrieb.md` | Gerüst für Update, Sicherung, Ernstfall |
| `docs/entscheidungen.md` | Wichtige Entscheidungen mit Begründung |
| `.github/workflows/pruefung.yml` | Platzhalter für die automatische Prüfung (wird beim Start ersetzt) |
| `.github/dependabot.yml` | Hinweise auf unsichere Pakete |
| `.gitignore`, `.env.beispiel` | Geheimnisse bleiben außerhalb des Repositorys |

## Die Vorlage verbessern
Am Ende jedes Projekts: „Ergänze die Lessons Learned und schlag Änderungen für die Vorlage vor.“
Übernommene Verbesserungen trägst du (oder Claude, mit Zugriff) in das Vorlagen-Repository ein – so wird jedes
Projekt besser gestartet als das vorige.

## Bestehende Projekte nachziehen
In einer Sitzung im bestehenden Repository: „Vergleiche dieses Projekt mit der Projektvorlage (CLAUDE.md und
PROJEKTSTART.md) und schlag vor, was fehlt.“ Vorher `CLAUDE.md` aus der Vorlage hineinkopieren.
