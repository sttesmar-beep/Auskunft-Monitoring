# Hilfe: Kennzahlen und Alarme

## Was gemessen wird
Der Collector öffnet im festen Takt die Abfahrtstafel jeder konfigurierten Haltestelle in der RMV-Web-App –
genau wie ein Fahrgast – und speichert jede angezeigte Abfahrt: Sollzeit, Prognose (falls vorhanden), Linie,
Ziel, Betreiber, tatsächlicher Abfahrtsort („Ab: …“) und Ausfall-Kennzeichen.

**Mischbetrieb (Standard seit 23.12.2026):** Je Runde misst der Browser nur eine **Stichprobe** von 5 Haltestellen
(reihum, jede kommt regelmäßig dran) wie ein Fahrgast. Alle anderen fragt der Collector **direkt** bei der Auskunft
ab – mit genau der Anfrage, die die Web-App selbst schickt, also dieselben Daten, in 0,2 s statt rund 18 s. Vor der
Direktabfrage prüft jede Runde an der Stichprobe, ob die direkte Abfrage dieselbe Tafel liefert wie der Browser;
klappt das nicht, misst sie automatisch alle Haltestellen im Browser (Alarm „Direktabfrage gestört“). In den
Messungen steht als Quelle `direct` (direkt) bzw. `net` (Browser). Umschalten auf „nur Browser“ und Größe der
Stichprobe: „Alarme & Benachrichtigung“ → „Messbetrieb“.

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
| Erfassung gestört | Eine abgefragte Haltestelle ließ sich N-mal in Folge nicht abrufen (z. B. rmv.de blockt, Layout geändert); deaktivierte/gelöschte Haltestellen zählen nicht |
| Keine Echtzeit an Haltestelle | Seit mindestens 15 min (`alerts.no_rt_stop_minutes`) Abfahrten auf der Tafel, aber **keine einzige** Prognose (ganze Tafel; fehlgeschlagene Messungen zählen nicht, die letzte gültige Messung muss jünger als 15 min sein). Bei 10-min-Takt meldet sich der Alarm also nach etwa 20 min. Der Text nennt die Linien, die **nirgends** (an keiner Haltestelle, in den letzten 3 Tagen = `alerts.never_rt_days`) eine Prognose hatten – eher fehlende Anbindung als Störung –, und die, die **anderswo** Echtzeit haben (mit Quote; dort auffällig). Linien/Betreiber „bekannt ohne Echtzeit“ zählen für diesen Alarm nicht mit (Haltestelle nur mit ihnen: kein Alarm) |
| Keine Echtzeit an allen Haltestellen | Seit mindestens 15 min (`alerts.no_rt_all_minutes`) an **allen** aktiven Haltestellen (mind. 2) keine Prognose – Echtzeitsystem im Hintergrund prüfen. Unabhängig vom Alarm je Haltestelle abschaltbar (0 = aus) |
| Ausfall Echtzeit Betreiber | Ein Betreiber hatte **an allen Haltestellen zusammen** seit mindestens 30 min (`alerts.outage_window_min`) keine Prognose, bei mindestens 3 Fahrten (`alerts.outage_min_trips`), obwohl er sonst ≥ 80 % Quote hat (7 Tage). Liefert er an einer Haltestelle noch Prognosen, gibt es keinen Alarm |
| Ausfall Echtzeit Linie | Nur für **überwachte Linien** (Dashboard: „Überwachte Linien“). Je Linie einstellbar: Minuten ohne Prognose (Standard 30), mindestens Fahrten (2), per Mail / per Teams, Überwachungszeit (z. B. 05:00–22:00; sonst ganztags). Ohne Eintrag gibt es keine Linien-Alarme |
| Quote niedrig | Gesamtquote der letzten 60 min unter einer Schwelle – **standardmäßig aus** (`low_quote_threshold = 0`) |
| Nie Echtzeit | Linie seit 3 Tagen ohne jede Prognose – Anbindung fehlt vermutlich. Erst wenn die Linie schon am ersten Tag des Zeitraums gemessen wurde (neue Haltestellen/Linien also frühestens nach gut 2 Tagen); der Text nennt den tatsächlichen Beginn. Nicht für „bekannt ohne Echtzeit“ |
| Echtzeit neu da (bekannte Lücke) | Ein als „bekannt ohne Echtzeit“ markierter Betreiber bzw. eine markierte Linie hatte in den letzten 24 h mindestens 3 Fahrten mit Prognose – Markierung prüfen und ggf. entfernen (Abdeckung → Lücken). Endet still, wenn die Markierung entfernt wird; standardmäßig nicht per Mail |
| Prognose immer = Soll | Alle Prognosen einer Linie haben 0 min Abweichung – Verdacht auf Pseudo-Echtzeit (ebenfalls erst nach so langer Beobachtung) |
| Erfassung unplausibel | Die letzten 3 Messungen einer Haltestelle (`alerts.implausible_runs`) kamen nur über den Ersatzweg (Text der Seite statt Datenabruf) **oder** hatten jeweils weniger als 30 % (`alerts.implausible_min_share`) der Abfahrten, die zu dieser Uhrzeit (± 1 h) in den letzten 7 Tagen üblich waren (mind. 5 Vergleichsmessungen). Meist hat rmv.de die Auskunft geändert – die Zahlen sind dann nicht verlässlich |
| Messrunde zu lang | Eine Messrunde (letzte Messdauer je Haltestelle + Pausen) dauert mehr als 80 % des Messtakts (`alerts.slow_cycle_share`) – Takt verlängern oder Haltestellen reduzieren, sonst fallen Messungen aus |
| Direktabfrage gestört | Nur im Mischbetrieb: so viele Runden in Folge wie bei „Erfassung gestört“ (`alerts.collector_failed_runs`) liefen ganz im Browser, weil die direkte Abfrage nicht klappte (abgelehnt, Fehlercode, andere Tafel als im Browser). Gemessen wird weiter, die Runde dauert aber wieder lange; der Text nennt den Grund |
| Web-App gestört | Nur im Mischbetrieb: In so vielen Runden in Folge zeigte die Stichprobe im Browser **keine einzige** Tafel – kommen direkt trotzdem Daten, liegt der Fehler in der Web-App (Endkundensicht gestört) |

Jeder Alarm wird einmal gemeldet, nach 24 h erinnert und mit einer **OK-Meldung** beendet, sobald er nicht mehr
zutrifft. „Keine Echtzeit …“ und „Ausfall Echtzeit …“ gelten erst als behoben, wenn wieder eine Prognose angezeigt wurde („OK: Echtzeit wieder
da“, mit Dauer der Störung) – gestörte Messungen beenden den Alarm nicht. Betreff: `[RMV-Monitor] ALARM: …` bzw.
`[RMV-Monitor] OK: …`.

Per Mail gehen standardmäßig nur „Keine Echtzeit an allen Haltestellen“, „Keine Echtzeit an Haltestelle“,
„Erfassung gestört“, „Erfassung unplausibel“, „Messrunde zu lang“, „Direktabfrage gestört“ und „Web-App
gestört“; alle übrigen stehen nur im Dashboard
(Reiter „Alarme 7 Tage“). Wer die Mail-Auswahl schon einmal im Dashboard gespeichert hat oder in `monitor.toml`
`mail_kinds` einträgt, muss neue Alarmarten dort selbst anhaken. Ausnahme „Ausfall Echtzeit Linie“: Mail und
Teams stellt man je überwachter Linie ein. Ein laufender Linien-Alarm bleibt auch außerhalb der Überwachungszeit
bestehen, bis wieder eine Prognose kommt; neue entstehen nur in dieser Zeit. Entfernt man eine Linie, endet ihr
Alarm ohne OK-Meldung („Linie nicht mehr überwacht“).

Ist nur **eine** Haltestelle aktiv, zeigt das Dashboard einen Hinweis: der Sammelalarm „an allen Haltestellen“
braucht mindestens zwei.

Alarme können zusätzlich in einen **Teams-Kanal** gehen (Spalte „per Teams“ im Dashboard, Einrichtung in
`docs/betrieb.md`). Die OK-Meldung kommt genau dort, wo auch der Alarm ankam; fällt Mail oder Teams aus, kommt
der Alarm über den anderen Weg.

Zusätzlich prüft der **Wächter** auf dem Server alle 15 min Container, Sicherung und Speicher, und jeden Morgen
um 06:30 kommt ein **Lagebericht** per Mail (Messungen, Quote, Haltestellen, aktive Alarme, Sicherung,
Speicher). Bleibt der Lagebericht aus, ist der Server oder der Mailversand gestört. Details: `docs/betrieb.md`.

## Dashboard
Die Seitenleiste hat zwei Gruppen: **Auswerten** (Übersicht, Betreiber, ITCS, Abdeckung) und **Einstellen**
(Haltestellen, Betreiber & ITCS verwalten, Alarme & Benachrichtigung). Zahlen in Tabellen zeigt der Browser in
seiner Sprache (deutsch: 26.115 und 89,5); Prozent steht im Spaltennamen.

Auf dem **Handy** steht ganz oben eine Zeile mit Echtzeitquote, Fahrten und Zahl der Alarme im gewählten
Zeitraum, damit die Quote ohne Scrollen zu sehen ist.

Ganz oben (am PC) die **aktiven Alarme**: gibt es welche, ein roter Block über die volle Breite („⚠ N aktive Alarme“, je
Alarm Art, Betroffenes und Dauer; Maus darauf zeigt Details), sonst eine schmale grüne Zeile „✓ Keine aktiven
Alarme“.

Darunter (aufklappen) **„Alarme quittieren oder beenden“**, je aktivem Alarm zwei Knöpfe:
- **Quittieren** – „ich kümmere mich“: Der Alarm bleibt sichtbar (ausgegraut, „quittiert 11:40“), es kommen
  **keine Erinnerungen** mehr. Ist er behoben, kommt die OK-Meldung wie gewohnt; tritt er später neu auf, gilt er
  wieder als nicht quittiert. Sind alle Alarme quittiert, wird der Block grau.
- **Beenden** – für hängengebliebene Alarme: Der Alarm endet **ohne OK-Meldung** (im Verlauf „im Dashboard
  beendet“). Besteht die Ursache weiter, wird er beim nächsten Takt **neu gemeldet**.

Lässt sich eine neue Haltestelle nach drei Messtakten nicht einrichten (Name passt nicht genau zum Vorschlag der
RMV-Auskunft), erscheint unter dem Alarmblock ein **gelber Hinweis** mit dem Grund – nur im Dashboard, ohne Mail.

Darunter links die **Wabe**: eine Sechseck-Kachel je Haltestelle nach der letzten Messung. Sie nutzt die
verfügbare Breite: Auf breiten Bildschirmen stehen mehr Kacheln je Reihe, auf schmalen weniger. Farbe: 🟢 mindestens eine
Prognose auf der Tafel, 🔴 Abfahrten, aber keine einzige Prognose, ⚪ keine Aussage (Messung gestört, nur Ausfälle,
noch keine Messung). Bei Grün zeigt der **Füllstand** von unten den Anteil der Abfahrten mit Prognose (hell = mit
Prognose, dunkel = ohne). Hat eine Haltestelle einen aktiven Alarm (keine Echtzeit, Erfassung gestört oder
unplausibel), bekommt die Kachel einen **roten Rand** und „⚠ Alarm“ (neben der Uhrzeit der Messung). Lange
Namen werden nach zwei Zeilen gekürzt, der volle Name steht im Hinweis (Maus auf die Kachel). Maus auf die Kachel zeigt Hinweise
(z. B. Fehlertext); die Tabelle mit allen Details steht auf der Seite „Haltestellen“. Neue Haltestellen bekommen
„⏳ wird eingerichtet“, bis der Collector ihre HAFAS-ID ermittelt hat.

**Automatisch aktualisieren** (Seitenleiste, Standard alle 2 min, auch 1 oder 5 min oder aus): Übersicht,
Betreiber und ITCS werden neu berechnet, ohne dass sich Filter oder Seite ändern; oben „Stand HH:MM“. Neue
Messungen kommen in Kennzahlen, Tabellen und Betreiber-/ITCS-Waben mit dem nächsten 10-Minuten-Stand an; Alarme
und die Haltestellen-Wabe zeigen immer den neuesten Stand. Der erste Aufruf nach einem neuen Stand rechnet kurz
(Abdeckung etwa 2 s), danach kommen Seiten aus dem Zwischenspeicher. Nach einem Neustart des Dashboards dauert der
allererste Aufruf der Abdeckung einmalig etwa 10 s. Die
Verwaltungsseiten aktualisieren sich nie selbst, damit Eingaben nicht verloren gehen. Für einen Bildschirm im Büro:
Adresse mit `&monitor=1` (Seitenleiste eingeklappt, Aktualisierung immer an), siehe `docs/betrieb.md`.

Über der Wabe die Zeile „Letzte 60 min: Daten aus N Haltestellen · M Betreiber · K ITCS-Systeme“.

Eigene Seiten **„Betreiber“** (`…/rmv-monitor?seite=betreiber-wabe`) und **„ITCS“** (`…?seite=itcs`): Alarmblock
und Wabe über die volle Breite, Filter wie in der Übersicht (bleiben beim Seitenwechsel erhalten).
- Eine Kachel je Betreiber bzw. ITCS-System, **letzte 60 Minuten** über alle Haltestellen.
  Füllstand und Prozent = Anteil der Fahrten mit Prognose, dazu „(a/b Fahrten)“. Die **Punkte** zählen die
  Haltestellen dieser Kachel: 🟢 mindestens eine Fahrt mit Prognose, 🔴 Fahrten, aber keine Prognose,
  ⚪ in den letzten 24 h gesehen, in 60 min keine Fahrt. Maus auf die Kachel zeigt Betreiber und Haltestellen.
  „⚠ Alarm“ bei einem aktiven Ausfall-Alarm des Betreibers.
- **ITCS:** Ein Betreiber zählt nur bei seinem System, wenn er **genau einem** ITCS zugeordnet ist. Betreiber mit
  mehreren Systemen stehen in der grauen Kachel **„mehrere Systeme“**, Betreiber ohne Eintrag in **„ohne Zuordnung“**.

Links (nur wenn eine ITCS-Zuordnung gepflegt ist) der Filter **ITCS-Systeme: alle | nur rms-RBL | ohne rms-RBL**
(rms-RBL = bei uns im Haus gehostet). Er gilt für Wabe, Kennzahlen, Heatmap und Tabellen. Betreiber mit gemischter
Zuordnung (im Haus und extern) oder ohne Zuordnung erscheinen nur unter „alle“. Sind Betreiber ausgeblendet, steht
darunter **„Ausgeblendete Betreiber zeigen (N)“**.

Rechts die Kennzahlen für den gewählten Zeitraum (2×2, bei wenig Platz untereinander). Unter der Echtzeitquote
steht der **Trend**: bei „letzte 24 h“ gegenüber den 24 h davor (aus den Messdaten), bei „Tage wählen“ gegenüber
den gleich vielen Tagen davor (1 Tag → Vortag, 7 Tage → die 7 Tage davor, aus den Tageswerten):
▲ besser, ▼ schlechter, → weniger als 0,5 Prozentpunkte Unterschied; Maus darauf zeigt die Quote vorher. Er fehlt,
wenn im Vergleichszeitraum weniger als 50 Fahrten lagen oder (bei „Tage wählen“) es dafür noch keine Tageswerte
gibt (sie entstehen nachts, siehe „Verlauf“). Daneben die Kachel **Messrunde**: wie lange eine Runde über alle
Haltestellen dauert (letzte Messdauer je Haltestelle + Pausen, dieselbe Schätzung wie der Alarm „Messrunde zu
lang“), im Verhältnis zum Takt. ✓ grün unter 60 %, ⚠ gelb bis zur Grenze (Einstellung „Messrunde zu lang“,
Standard 80 %; ist der Alarm aus, gilt 100 %), ⛔ rot darüber. „Platz für ca. N weitere Haltestellen“ rechnet mit
der Ø-Dauer je Haltestelle + Pause. Bei 2 gleichzeitigen Abfragen wird beides auf die zwei Stränge verteilt
(grobe Schätzung; die echte Dauer steht im Protokoll). Die Ø-Dauer je Haltestelle (24 h) steht auf der Seite „Haltestellen“.

**Echtzeitquote je Stunde** (Heatmap): Zeilen = abgefragte Haltestellen oder Betreiber, Spalten = Sollzeit-Stunde,
letzte 24 h oder 7 Tage (eigene Auswahl, unabhängig vom Zeitraum links). Grau = um die Vergleichsquote des
Betreiber-Alarms (Standard 80 %), rot = darunter, blau = darüber. Gestrichelte Zellen: weniger als 3 Fahrten, keine
Aussage. Schlechteste Zeile oben. Maus auf eine Zelle zeigt Quote und Fahrten; Reiter „Tabelle“ zeigt dieselben
Zahlen als Liste.

Links: **Zeitraum** – Standard **„letzte 24 h“** (rollierend, Sollzeit der Abfahrten), oder **„Tage wählen“**
(ganze Kalendertage im Datumsfeld, wie früher; Standard dort die letzten 7 Tage); Haltestellen „Alle“ oder „Auswahl“ (dann Einzelauswahl). Die Tabellen Betreiber/Linien/
Abfahrtsorte zeigen nur Zeilen ab einer Mindestzahl Fahrten (Standard 20, Feld darüber; die Zahl ausgeblendeter
Zeilen steht dabei) und sind nach Fahrten ohne Echtzeit sortiert, meiste zuerst.
„Verlauf“ zeigt die Echtzeitquote je Tag (bis zu einem Jahr, mit den Filtern links, ohne heute) als Linie und
Tabelle. Grundlage sind die **Tageswerte**, die der Collector jede Nacht ab 3 Uhr speichert; sie bleiben erhalten,
wenn alte Messdaten gelöscht werden. Ein ausgeblendeter Betreiber fehlt auch im Verlauf, rückwirkend.
„Messungen 24 h“ zeigt, ob der Abruf funktioniert (Quelle `net` = HAFAS-Daten, `dom` = Textauswertung).

## Haltestellen
Im Dashboard links in der Seitenleiste die Seite **„Haltestellen“** wählen (direkt: `…/rmv-monitor?seite=haltestellen`).
Vier Reiter:
- **Je Haltestelle** (letzte 7 Tage, ohne ausgeblendete Betreiber): Echtzeitquote, Fahrten je Tag, Linien, davon
  **nur hier** gesehen, Betreiber nur hier, letzte Messung und der **Beitrag** in Worten („einzige Haltestelle
  für 2 Betreiber und 6 Linien“ oder „nichts Eigenes“ = Kandidat zum Tauschen). Eine Linie = Betreiber +
  Liniennummer (ohne „Bus“ usw.).
- **Karte:** Punkt je aktiver Haltestelle (Lage aus der Auskunft), Farbe nach Echtzeitquote der letzten 7 Tage:
  grün ab der Vergleichsquote der Alarme (Standard 80 %), gelb ab 50 %, sonst rot, grau ohne Fahrten. Maus auf
  den Punkt zeigt Name, Quote und Beitrag. Die Kartenbilder lädt der Browser von CARTO (OpenStreetMap-Daten).
- **Letzte Messung:** Status, Abfahrten und Messdauer je Haltestelle nach der letzten Messung.
- **Verwalten:**
  - **Hinzufügen:** nur den Namen eintragen, **genau** wie er in der RMV-Auskunft als Vorschlag erscheint
    (z. B. „Wiesbaden Hauptbahnhof“). Bei der nächsten Messung (spätestens nach einem Takt) sucht der Collector den
    Namen wie ein Fahrgast und übernimmt die HAFAS-ID. Passt kein Vorschlag genau, steht der Grund unter „Hinweis“
    (nach drei Takten auch gelb in der Übersicht); dann den Eintrag löschen und mit dem richtigen Namen neu anlegen.
  - **Deaktivieren/Aktivieren:** deaktivierte Haltestellen werden nicht mehr gemessen und zählen für keinen Alarm;
    der Verlauf bleibt erhalten.
  - **Löschen** (mit Haken „Ja, wirklich löschen“): die Haltestelle wird nicht mehr gemessen und verschwindet aus
    Liste und Ampel. Ihre **Messdaten bleiben erhalten** (Quoten der Vergangenheit stimmen weiter), und
    `monitor.toml` legt sie nicht wieder an. Wird derselbe Name neu angelegt, kommt sie mit HAFAS-ID und Verlauf
    zurück. Haltestellen ohne HAFAS-ID (z. B. Tippfehler) werden ganz entfernt.
  - **Alarme beim Deaktivieren/Löschen:** laufende Alarme dieser Haltestelle werden **still beendet** (keine
    OK-Mail, denn die Echtzeit ist ja nicht wieder da); im Reiter „Alarme 7 Tage“ steht als Grund
    „beendet (Haltestelle entfernt)“. Sind danach weniger als 2 Haltestellen aktiv, endet auch „Keine Echtzeit an
    allen Haltestellen“ still.
  - Haltestellen aus `[[stops]]` in `monitor.toml` werden übernommen, wenn es sie noch nicht gibt. Danach gilt die
    Einstellung im Dashboard (eine dort deaktivierte Haltestelle bleibt deaktiviert).

## Verlauf
Echtzeitquote je **Betreiber** oder je **ITCS-System** über Tage, Wochen (ab Montag) oder Monate, aus den
Tageswerten je Linie, die der Collector jede Nacht schreibt. Diese bleiben, auch wenn alte Messdaten gelöscht werden.
- Der heutige Tag fehlt (er wird erst nachts zusammengefasst); für die letzten 24 h siehe „Übersicht“.
- **ITCS** nach der aktuellen Zuordnung („Betreiber & ITCS verwalten“), auch für zurückliegende Tage: eine
  korrigierte Zuordnung gilt rückwirkend. Betreiber mit mehreren Systemen stehen unter „mehrere Systeme“, ohne
  Zuordnung unter „ohne Zuordnung“ (wie die Waben). Ausgeblendete Betreiber fehlen.
- Diagramm: die 7 Betreiber bzw. Systeme mit den meisten Fahrten, die übrigen zusammengezählt als „Sonstige“.
- Tabelle (schlechteste zuerst): Quote, Fahrten, ohne Echtzeit, Ausfälle über den ganzen Zeitraum; letzte Periode
  und **Veränderung** gegen die vorletzte in Prozentpunkten (erst ab 50 Fahrten in der vorletzten).
  **Prognose = Soll %**: Anteil der Echtzeit-Fahrten, deren Prognose nie vom Fahrplan abwich – ein hoher Wert
  deutet auf Scheinechtzeit (Soll als Prognose).
- „Echtzeitquote % je …“: Quote je Gruppe und Periode als Tabelle; „Verlauf als CSV“ für Excel.
- **Linien je Betreiber/ITCS**: alle Linien der gewählten Gruppe mit denselben Spalten, auch als CSV.
- Gegengerechnet: Summe aller Gruppen eines Tages = Tageswert der Übersicht; ITCS = Summe seiner Betreiber.

## Abdeckung
Seite **„Abdeckung“** (`…/rmv-monitor?seite=abdeckung`; Erklärungen hinter den „?“): Wie gut erfassen die abgefragten Haltestellen die
Betreiber und ITCS-Systeme? Zeitraum 1, 7 oder 14 Tage (Standard 7). **Dünn** = an weniger als 2 Haltestellen
oder mit weniger als 30 Fahrten je Tag (beides oben änderbar). Ausgeblendete Betreiber zählen nur mit Haken.
Es zählen nur **aktive** Haltestellen: gelöschte und deaktivierte nicht, auch wenn ihre Messdaten noch im
Zeitraum liegen – die Seite zeigt, was mit den heutigen Haltestellen gemessen wird (nach einem Tausch sofort).
- **Optimieren:**
  1. dünn abgedeckte Betreiber, rms-RBL zuerst – hier hilft eine weitere Haltestelle;
  2. Haltestellen **ohne eigenen Beitrag**: alle ihre Betreiber **und Linien** werden auch an anderen
     Haltestellen gemessen (wie „nichts Eigenes“ auf der Seite „Haltestellen“). Spalte **„gemeinsam
     weglassbar“** (✓): diese lassen sich zusammen weglassen, ohne dass etwas verloren geht – zwei Haltestellen
     können sich sonst gegenseitig abdecken. Geprüft wird die längste Messdauer zuerst;
  3. **unverzichtbare** Haltestellen (einziger Messpunkt für mindestens einen Betreiber);
  4. **Neue Haltestelle:** die **50** Haltestellen aus dem Fahrplan, die die Messung am meisten verbessern (mit
     Kreis-Auswahl; als CSV über das Symbol an der Tabelle). Reihenfolge **„gültige Daten“** (Standard): zuerst Betreiber/ITCS, die dort **erstmals
     gemessen** würden, dann **dünne** Betreiber/ITCS (Schwelle oben auf der Seite), die einen weiteren
     Messpunkt bekommen – jeweils rms-RBL zuerst –, dann Linien, die noch an keiner unserer Haltestellen gesehen
     wurden. Umschalter **„neue Linien“**: nur nach neuen Linien. Zur Haltestelle zählen alle Steige im Umkreis
     von 200 m (wie die Abfahrtstafel). Schrittweise: jede Zeile zählt nur, was die Zeilen darüber nicht schon
     bringen; ein dünner Betreiber zählt, bis er mit den Abfahrten laut Fahrplan die Schwelle erreicht. Der Name kommt aus dem Fahrplan (gtfs.de) und weicht oft vom Vorschlag der RMV-Auskunft ab
     (z. B. „F Hauptbahnhof Südseite“) – vor dem Anlegen in der Auskunft den genauen Namen nachsehen. Linien, die
     die Auskunft nie zeigt (z. B. Fernbusse), unter „RMV-Gebiet“ → „Zuordnung“ auf „nicht zählen“ setzen.
     **Direkt anlegen:** Zeile anklicken (Kästchen links) → Feld „Name in der RMV-Auskunft“ (mit dem
     Fahrplannamen vorbelegt, änderbar) → „Haltestelle anlegen“. Die HAFAS-ID ermittelt der Collector bei der
     nächsten Messung; erst danach zählt die neue Haltestelle in den Vorschlägen als gemessen;
  5. **Tauschpaare:** je gemeinsam weglassbare Haltestelle der nächste Vorschlag aus 4 – gleiche Messzeit,
     mehr Nutzen („gewinnt“: erstmals gemessen, stärkt dünne, neue Linien). **Tauschen:** Paar anklicken, Namen
     prüfen, Haken setzen → „Tauschen“: die neue Haltestelle wird angelegt und die alte **deaktiviert** (nicht
     gelöscht; Verlauf bleibt, unter „Haltestellen“ → „Verwalten“ wieder aktivierbar). Gibt es den Namen schon,
     passiert nichts – die alte bleibt aktiv.

  In 4 und 5 zeigt **„Echtzeit bisher“** die Quote der Betreiber, die der Vorschlag bringt, an den bisherigen
  Haltestellen: „unbekannt (nie gemessen)“, „bekannt ohne Echtzeit“ oder z. B. „Lust 17 %“. Bringt ein
  Vorschlag nur Betreiber mit 0 %, misst die neue Haltestelle vermutlich nur eine Lücke.
- **Lücken:** alle Betreiber und Linien (Liniennummer + Betreiber) mit höchstens 20 % Echtzeit im Zeitraum
  (Schieberegler), mit Haltestellen, Fahrten je Tag, „Betreiber gemessen seit“ (aus den Tageswerten) und
  „zuletzt gesehen“; Knopf **„Lückenliste als CSV (Excel)“** zum Weitergeben an Betreiber oder Leitstelle.
  Zeilen anklicken → Notiz (z. B. Ansprechpartner) → **„Markieren“**: Status **„bekannt ohne Echtzeit“**. Dann
  kein Alarm „Keine Echtzeit an Haltestelle“ (diese Fahrten zählen dort nicht mit) und kein „Nie Echtzeit“
  mehr; in **allen Quoten zählen sie weiter** (anders als ausgeblendete Betreiber). Kommt später doch
  Echtzeit, meldet der Hinweis „Echtzeit neu da“. Markierungen unten im Aufklapper „Markiert als …“ wieder
  entfernen; jede Änderung steht im Änderungsprotokoll.

  Alle Auswertungsseiten rechnen mit dem Stand der letzten vollen 10 Minuten (wie der Messtakt; oben „Stand
  HH:MM“) und merken sich das Ergebnis: Seitenwechsel und erneute Aufrufe dauern dann unter einer Sekunde, nur
  der erste Aufruf nach einem neuen Stand rechnet neu. Neue Messungen erscheinen also höchstens 10 min später,
  Änderungen an Haltestellen und Einstellungen sofort; Alarme rechnet der Collector unabhängig davon.
- **Betreiber / ITCS:** Tabellen mit Haltestellen, Fahrten je Tag, Echtzeitquote, Stunden mit
  Fahrten, zuletzt gesehen; sortierbar per Klick auf die Spalte, Download als CSV über das Symbol oben rechts.
  Ein Betreiber mit mehreren ITCS-Systemen zählt bei jedem.
- **Nie gemessen:** Betreiber aus der ITCS-Zuordnung, die im Zeitraum an keiner Haltestelle vorkamen.
- **RMV-Gebiet (Abdeckungsquote):** Welcher Anteil **aller Abfahrten im RMV-Gebiet** laut Soll-Fahrplan
  (DELFI, ein Werktag, 5 kreisfreie Städte und 16 Landkreise in Hessen; Haltestellen über ihre Lage
  den Kreisen zugeordnet, Grenzen © GeoBasis-DE / BKG) ist erfasst?
  - **Linien gesehen** = die Linie fuhr im Zeitraum an einer unserer Haltestellen ab; dann zählen **alle** ihre
    Abfahrten im RMV-Gebiet. Wiedergefunden wird sie im Fahrplan über die Liniennummer (ohne „Bus“ usw.) an
    einer Fahrplan-Haltestelle im Umkreis von 300 m – unabhängig vom Betreibernamen (gtfs.de nennt oft
    Aufgabenträger wie traffiQ oder RMV statt der Betreiber).
  - **Betreiber gemessen** = weiter gefasst: der Betreiber der Linie kam im Zeitraum vor. Ein Betreiber nutzt
    in seinem Gebiet in der Regel ein ITCS; seine Echtzeitquote ist damit auch für Fahrten bekannt, an deren
    Haltestellen wir nicht messen.
  - Reiter **Landkreise** (wo fehlt Abdeckung, geringste zuerst), **Fahrplan-Betreiber** (wer fehlt, nicht
    gemessene mit den meisten Abfahrten zuerst), **Linien**, **Zuordnung**.
  - **Zuordnung:** Fahrplan und Auskunft nennen Betreiber manchmal verschieden. „(automatisch)“ = gleicher Name
    ohne Rechtsform und Satzzeichen, sonst „über Linien“ (alle wiedergefundenen Linien gehören einem
    Betreiber); „mehrere“ = Aufgabenträger mit Linien verschiedener Betreiber, zählt je Linie. Sonst den Betreiber der Auskunft auswählen oder „(nicht zählen)“
    (z. B. Fernverkehr, gehört nicht zur Grundgesamtheit) und speichern; Änderungen stehen im Protokoll.
    Ausgeblendete Betreiber zählen nicht zur Grundgesamtheit (mit Haken oben wieder) – auch einzelne Linien,
    die an gemessenen Haltestellen nur ausgeblendete Betreiber fahren (z. B. unter traffiQ).
  - Den Fahrplan liest der Server monatlich ein (`docs/betrieb.md`, „Fahrplan für die Abdeckungsquote“); Stichtag
    und Stand stehen über den Tabellen.
Zahlen aus `metrics.py` (dieselben Fahrten und Quoten wie in der Übersicht).

## Betreiber & ITCS verwalten
Seite **„Betreiber & ITCS verwalten“** (direkt: `…/rmv-monitor?seite=betreiber`):
- **Betreiber ausblenden** (z. B. ohne RBL, für uns uninteressant): Betreiber auswählen, Grund eintragen. Er
  verschwindet aus Wabe, Kennzahlen, Heatmap, Tabellen, Linienauswahl und **allen Alarmen**; laufende Alarme des
  Betreibers enden still („Betreiber ausgeblendet“). Die **Messdaten bleiben gespeichert**; nach dem Einblenden
  zählen sie wieder mit, auch rückwirkend. Ausblenden und Einblenden stehen im Protokoll.
- **ITCS-Zuordnung:** Liste mit drei Spalten `ITCS / RBL-Quelle`, `rms-RBL` (Ja/Nein), `Betreiber` einfügen
  (aus Excel kopiert, Tab oder `;` getrennt, Kopfzeile erlaubt), Haken setzen, „Zuordnung übernehmen“. Die Liste
  ersetzt die bisherige vollständig (alles oder nichts); kaputte Umlaute („Ã¼“) werden repariert, Zeilen mit
  „Doppellieferung“ übergangen, Fehler mit Zeilennummer gemeldet. Ein ITCS muss in allen Zeilen dieselbe
  rms-RBL-Angabe haben.
- **Prüfung:** Betreiber, die in den letzten 7 Tagen gemessen wurden, aber keine Zuordnung haben, stehen als
  Warnung darunter (sie landen in der Kachel „ohne Zuordnung“).

## Alarme & Benachrichtigung einstellen
Im Dashboard links in der Seitenleiste die Seite **„Alarme & Benachrichtigung“** wählen (direkt: `…/rmv-monitor?seite=alarme`).
Oben steht die **Kurzübersicht** als Tabelle: je Alarmart aktiv, wann sie meldet und wohin (✓ bei Mail bzw.
Teams; ohne Haken nur im Dashboard); ausgeschaltete Alarmarten stehen unten. Darunter vier Reiter:
- **Alarme**: je Alarmart eine Karte (Erklärung hinter dem „?“ am Namen) mit den Häkchen **aktiv**, **Mail** und **Teams**, den Werten
  und der Regel als Satz mit den eingestellten Werten („Alarm, wenn …“). Die Karten sind in drei Gruppen
  geordnet: **Echtzeitsystem** (die eigentliche Aufgabe), **Messung** (funktioniert der Monitor selbst?) und
  **Hinweise zur Datenqualität** (eingeklappt, standardmäßig nicht per Mail). „aktiv“ ist der einzige
  Ausschalter; bei ausgeschalteter Alarmart sind die Werte ausgegraut und bleiben für später erhalten.
  Ungespeicherte Änderungen zeigt ein gelber Hinweis oben; gespeichert wird mit **Alarme speichern** unten.
  Die **überwachten Linien** stehen bei „Ausfall Echtzeit Linie“; Änderungen dort gelten sofort.
- **Meldewege**: Mail-Empfänger (mit Komma getrennt; leer = `MAIL_TO` aus `monitor.env`), Erinnerung nach
  Stunden, **Meldewege speichern**; dazu **Testmail senden**, **Testnachricht an Teams** und **Probealarm
  senden** (schickt „Keine Echtzeit an allen Haltestellen“ und die OK-Meldung dazu, genau wie im Ernstfall,
  mit `PROBE` im Betreff; der Alarmzustand bleibt unberührt).
- **Messbetrieb**: Messtakt (im Dashboard mindestens 10 min), Betriebszeit, Wochentage, gleichzeitige Abfragen
  (1 = nacheinander, 2 = zwei Browser versetzt; kürzere Runde, mehr Last), **Messdaten aufbewahren** (Standard
  30 Tage, 0 = unbegrenzt, sonst mindestens 30; ältere Messungen löscht der Collector jede Nacht ab 3 Uhr, ältere
  Zeiträume sind danach nicht mehr auswertbar), **Messbetrieb speichern**.
- **Protokoll**: jede Änderung mit Zeitpunkt; **Zurücksetzen** aller Einstellungen (erst nach dem Haken
  „Ja, alle Einstellungen zurücksetzen“; danach gilt wieder `monitor.toml`).

In `monitor.toml` schaltet weiterhin auch der Wert 0 eine Regel ab (z. B. `low_quote_threshold = 0`); im
Dashboard erscheint sie dann als nicht aktiv.

Gespeichert wird nur, was von `monitor.toml` abweicht; jede Änderung steht im Reiter **Protokoll**.
Der Collector übernimmt Änderungen beim nächsten Takt, ohne Neustart.
Der Zugang zum Mailserver (SMTP, Passwort) wird bewusst **nicht** im Dashboard eingestellt, sondern nur in
`/etc/rmv-monitor/monitor.env` (siehe `docs/betrieb.md`).

