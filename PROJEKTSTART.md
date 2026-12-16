# Projektstart – fester Ablauf

Auslöser: „Neues Projekt, führe den Projektstart durch.“
Claude arbeitet die Schritte der Reihe nach ab und hält sich dabei an `CLAUDE.md` (erst reden, dann umsetzen).
Erst wenn die Abnahme (Schritt 6) abgehakt ist, beginnt die erste Fachfunktion. Ziel: später nichts umbauen müssen.

## 1. Klären (nur fragen, noch nichts bauen)
Höchstens 6 Fragen auf einmal, jede mit Vorschlag. Antworten in `CLAUDE.md` › „Dieses Projekt“ eintragen.

- **Zweck:** Welches Problem löst es? Was ist das Ergebnis für den Nutzer?
- **Nutzer:** Nur ich, ein Team, extern? Brauchen sie eine Anmeldung, verschiedene Rechte?
- **Daten:** Welche Daten, woher, wie groß, wie vertraulich? Was muss dauerhaft gespeichert werden?
- **Ort:** Läuft es lokal, auf einem eigenen Server, in der Cloud, als Skript ohne Server?
- **Ergebnisse:** Bildschirm, Exporte (Excel/PDF), Schnittstelle, E-Mails?
- **Technik:** Gibt es Vorgaben? Wenn nicht: Claude schlägt eine Technik vor, mit Begründung und Alternative,
  und hält die Entscheidung in `docs/entscheidungen.md` fest.

## 2. Grundgerüst in der gewählten Technik
- [ ] Projektstruktur (Code, Tests, Werkzeuge, Doku getrennt)
- [ ] Formatierer, Linter, Typprüfung mit Konfiguration im Repository
- [ ] Paketversionen **fest** (Lock-Datei), Obergrenzen für Hauptversionen
- [ ] Test-Gerüst: ein erster Test, Testdaten-Generator mit Sonderfällen, Snapshot-Helfer
- [ ] CI (`.github/workflows/pruefung.yml`): Format, Linter, Typprüfung, Tests, Start-/Seitenprüfung
- [ ] Dependabot für die gewählte Paketverwaltung ergänzen (`.github/dependabot.yml`)
- [ ] Logging eingerichtet (kein print)
- [ ] README ausgefüllt: Zweck, lokal starten, testen

## 3. Sicherheit von Anfang an
- [ ] Geheimnisse: Datei außerhalb des Repos (z. B. `/etc/<projekt>.env`, chmod 600), Vorlage `.env.beispiel` ohne Werte
- [ ] Pfade zu Geheimnis- und Systemdateien per Umgebungsvariable umlenkbar (für Tests)
- [ ] Falls Nutzer: Anmeldung mit **eigenen Konten**, Passwort-Hash, Abmelden, Sperre nach Fehlversuchen, Rollen falls nötig
- [ ] Falls im Netz erreichbar: **HTTPS** (z. B. Reverse-Proxy mit automatischem Zertifikat)
- [ ] Datenbankzugriff nur mit Parametern
- [ ] Dienst läuft unter eigenem, eingeschränktem Benutzer

## 4. Betrieb (falls es einen Server gibt)
- [ ] Einrichtungsskript (`tools/server.sh` o. ä.): Dienst, Benutzer, Rechte, HTTPS
- [ ] Update-Befehl: holen → Pakete → Tests **auf dem Server als Dienst-Benutzer** → Prüfung mit echten Daten →
      Neustart; bei jedem Fehler automatischer Rücksprung; Protokoll; Sperre gegen Doppelstart
- [ ] Tägliche Sicherung mit Status, Aufräumen alter Stände, Kopie an zweiten Ort
- [ ] Probe-Wiederherstellung als Befehl (entpacken in Testordner, Daten lesen, App damit starten, aufräumen)
- [ ] Benachrichtigung bei Fehlern (E-Mail oder Push) – Kanal mit dem Auftraggeber klären
- [ ] `docs/betrieb.md`: Update, Sicherung, Ernstfall Schritt für Schritt, kopierbare Befehle

## 5. Arbeitsweise festhalten
- [ ] `CLAUDE.md` › „Dieses Projekt“ vollständig (Prüfbefehle, Push-Befehl, Server)
- [ ] Erste Einträge in `docs/entscheidungen.md` (Technik, Hosting, Anmeldung)
- [ ] Hilfe für Nutzer geplant (Seite in der App oder Handbuch), wächst mit jeder Funktion

## 6. Abnahme
Claude geht diese Liste mit dem Auftraggeber durch und zeigt jeweils den Nachweis (CI grün, Screenshot,
Ausgabe des Befehls). Nicht Zutreffendes wird mit Begründung gestrichen, nicht stillschweigend weggelassen.

- [ ] CI grün mit allen Prüfungen
- [ ] Ein Probe-Update auf dem Zielsystem inkl. absichtlich fehlgeschlagenem Update → Rücksprung funktioniert
- [ ] Eine Sicherung erstellt und probeweise wiederhergestellt
- [ ] Anmeldung/HTTPS geprüft (falls zutreffend)
- [ ] README, `docs/betrieb.md`, `docs/entscheidungen.md` vorhanden

## Bei jeder neuen Funktion danach
- [ ] Vorschlag besprochen und freigegeben
- [ ] Tests (inkl. Gegenrechnung mit bestehenden Zahlen), Screenshot geprüft
- [ ] Hilfe/Doku ergänzt
- [ ] Commit/Push nach Freigabe, CI grün, Update auf dem Server
