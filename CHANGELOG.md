# Changelog

Versionsschema: kleine Änderung → letzte Stelle, mittlere Änderung → mittlere Stelle, große Änderung → erste Stelle.
Die Versionsnummer steht in `app/__init__.py` und wird mit jeder Änderung erhöht (mit Eintrag in dieser Datei).

## 1.12.2 – 2026-12-19
- PRTG: Die Kanäle *Health*, *Last run result*, *Automatic sync enabled* und *Sync running* zeigen nur noch die Zahl
  (0 / 1 / 2 bzw. 0 / 1) – ohne den Einheitentext „0=OK 1=Warn 2=Err“ bzw. „1=yes“. PRTG übernimmt die Einheit nur
  beim Anlegen eines Kanals: Bestehende Sensoren behalten den alten Text, bis der Sensor neu angelegt wird.

## 1.12.1 – 2026-12-19
- PRTG: Die Sensor-Meldung zeigt nur noch den Status (0 = OK, 1 = Warnung, 2 = Fehler) statt eines langen Textes.
  Der ausführliche Grund steht weiterhin in `/api/health?token=…` (Feld `text`).

## 1.12.0 – 2026-12-19
- **Monitoring mit PRTG** (wie in mailrouter-office365): neuer Reiter *Konfiguration → Monitoring*. Nach *Token
  erzeugen* holt der PRTG-Sensor „HTTP Daten (erweitert)“ die Werte über `/api/prtg?token=…` ab (JSON, mit
  `&format=xml` als XML). 22 Kanäle: *Health* (0 OK / 1 Warnung / 2 Fehler, mit Grenzwerten), Ergebnis, Dauer und
  Zahlen des letzten Abgleichs, Zeit seit dem letzten erfolgreichen Abgleich, Dauer eines laufenden Abgleichs,
  Abgleiche / Fehlschläge in 24 h, Kontakte im Ziel, letztes Webhook-Ereignis, Fehler / Warnungen im Protokoll,
  Datenbankgröße. Die Sensor-Meldung nennt den Grund einer Warnung oder eines Fehlers.
- Zusätzlich `/api/health?token=…` (schlichtes JSON, HTTP 503 bei Fehler) für andere Monitoring-Werkzeuge.
- Token verschlüsselt gespeichert, abschaltbar; die Zugriffsliste gilt auch für den Endpunkt. Erfolgreiche Abfragen
  erscheinen nicht im Zugriffsprotokoll.

## 1.11.5 – 2026-12-18
- `TRUSTED_PROXIES` akzeptiert jetzt auch Hostnamen, z. B. den Containernamen des Reverse Proxys
  (`TRUSTED_PROXIES=nginx-proxy`). Der Name wird über Dockers internes DNS aufgelöst, jede Minute aktualisiert und –
  wenn eine Anfrage von einer unbekannten Adresse kommt – nach spätestens 10 Sekunden erneut aufgelöst. Bekommt der
  Proxy-Container nach einem Neustart eine andere IP, muss nichts angepasst werden. Ist der Name vorübergehend
  nicht auflösbar, bleiben die zuletzt bekannten Adressen gültig.
- Der Eintragsvorschlag im Protokoll nennt den Containernamen des Proxys statt seiner IP, sofern Docker ihn liefert.

## 1.11.4 – 2026-12-18
- Protokoll meldet, über welchen Proxy Anfragen hereinkommen (einmal je Proxy-Adresse), und schlägt – solange
  `TRUSTED_PROXIES` nicht gesetzt ist – den passenden Eintrag vor (`TRUSTED_PROXIES=172.18.0.5`). Schickt ein
  nicht vertrauter Rechner `X-Forwarded-For`, wird das ebenfalls mit Eintragsvorschlag gemeldet.

## 1.11.3 – 2026-12-18
- Selektion: SuperOffice liefert bereits auf der ersten Seite alle Mitglieder (im echten Lauf 1007), schickt aber
  trotzdem einen `odata.nextLink`, der dieselben Datensätze erneut liefert. Das wurde als Fehler gewertet
  („dieselben 1007 Datensätze erneut geliefert“). Jetzt ist der Abruf damit sauber beendet; das Protokoll
  vermerkt es. Bei Archiv-Abfragen bleibt es ein Fehler.

## 1.11.2 – 2026-12-18
- **Selektionen mit mehr als 1000 Mitgliedern** werden jetzt vollständig geladen. Der Endpunkt
  `Selection/{id}/Members` kennt laut SuperOffice-Doku weder `$top`/`$skip` noch `$orderby` – SuperOffice
  ignorierte `$skip` und lieferte immer dieselbe Seite. Geblättert wird jetzt über den `odata.nextLink`, den
  SuperOffice in jeder Antwort mitschickt. Archiv-Abfragen blättern weiter mit `$top`/`$skip`.
- Die Seitengröße wird im Reiter „SuperOffice-Daten“ nur noch bei Archiv-Abfragen angezeigt.
- Untergrenze der Seitengröße von 1000 auf 250 gesenkt (250–5000, Standard bleibt 1000).

## 1.11.1 – 2026-12-18
- SuperOffice-Abruf hing bei mehr Datensätzen als die Seitengröße: Ignoriert SuperOffice `$skip`, kam bei jedem
  Abruf dieselbe Seite zurück, und die Schleife lief bis zu 2000-mal weiter – ohne Fehlermeldung. Jetzt wird jede
  Seite auf bereits geladene Datensätze geprüft; kommt nur Bekanntes zurück, bricht der Lauf sofort mit einer
  klaren Meldung und einer Abhilfe ab (Seitengröße erhöhen oder Archiv-Abfrage verwenden).
- Protokoll zeigt beim Blättern die Seitennummer („… Datensätze geladen (Seite 2)“).

## 1.11.0 – 2026-12-17
Sicherheitsprüfung und Behebungen:
- **Zugriffsliste ließ sich umgehen:** Mit einem manipulierten Host-Header (z. B. `Host: server/healthz?`) wurde
  ein Aufruf als Healthcheck bzw. Webhook erkannt und an der Zugriffsliste vorbeigelassen (Starlette-Lücke
  GHSA-86qp-5c8j-p5mr). Die Prüfung verwendet jetzt den tatsächlichen Routing-Pfad.
- FastAPI 0.115.6 → 0.168.2 mit Starlette 0.41.3 → 1.10.0 (u. a. DoS über den Range-Header bei Dateien,
  ignorierte Formular-Limits). Starlette steht jetzt ausdrücklich in `requirements.txt`, damit Dependabot es prüft.
- Abmelden sperrt die Sitzung auch auf dem Server – ein kopiertes Cookie gilt danach nicht mehr. Abmelden
  erfordert das CSRF-Token. Bestehende Anmeldungen müssen sich nach dem Update einmal neu anmelden.
- Sicherheits-Header für alle Antworten (`X-Frame-Options`, `Content-Security-Policy: frame-ancestors`,
  `X-Content-Type-Options`, `Referrer-Policy`).
- Darstellungs-Umschalter: Rücksprung nur noch auf eigene Seiten (`/\\host` wurde als fremde Adresse gedeutet).
- Webhook: ungültiger `Content-Length`-Header ergibt 400 statt 500.
- Excel-Import mit `defusedxml` (Schutz gegen präparierte XML-Inhalte).
- `TRUSTED_PROXIES`: Warnung beim Start, wenn nicht gesetzt; README und `.env.example` erklären, warum nur der
  eigene Proxy (oder `none`) eingetragen werden sollte.
- Nach dem Update das Image neu bauen: `docker compose up -d --build`.

## 1.10.1 – 2026-12-16
- Sicherheitsupdates der Abhängigkeiten (Dependabot): `python-multipart` 0.0.20 → 0.0.34
  (u. a. Denial of Service beim Auswerten von Formularen), `cryptography` 44.0.0 → 51.0.1
  (u. a. OpenSSL in den Wheels), `jinja2` 3.1.4 → 3.1.6 (Sandbox-Ausbrüche).
  Nach dem Update das Image neu bauen: `docker compose up -d --build`.

## 1.10.0 – 2026-12-16
- Neue Weboberfläche im Stil von MailRouter: Seitenmenü links mit Icons (Übersicht, Einstellungen →
  Konfiguration / Zugriff), schmale Kopfleiste mit Seitentitel, Status-Anzeige des Zeitplans,
  Darstellungs-Umschalter (automatisch → hell → dunkel, pro Browser gespeichert) und Benutzermenü mit Abmelden.
  Auf schmalen Bildschirmen klappt das Menü über ☰ aus.
- Übersicht: Statuszeile (Zustand, nächster Lauf, Intervall, Quelle/Ziel) und Kacheln mit den Zahlen des
  letzten Laufs; „Testlauf“ und „Vollabgleich“ im ⋯-Menü neben „Synchronisieren“.
- Konfiguration: Reiter als Menü links mit Icons (auf schmalen Bildschirmen oben); die Speicherleiste
  zeigt ungespeicherte Änderungen an und warnt beim Verlassen der Seite.
- Lauf-Details mit Kacheln; Warnungen und Fehler im Protokoll farbig. Erfolgsmeldungen erscheinen kurz unten rechts.
- Neue Anmeldeseite, überarbeitetes Farbschema (hell und dunkel).

## 1.9.3 – 2026-12-08
- README: Hinweis ganz oben – privates Hobbyprojekt, Nutzung auf eigenes Risiko, kein Support; echte
  Sicherheitslücken bitte vertraulich über *Security → Report a vulnerability* melden.
- Neue `SECURITY.md` mit dem Ablauf für vertrauliche Meldungen von Sicherheitslücken.
- Code-Kommentare in `app/access.py` und `app/proxy.py` verweisen jetzt auf das Projekt `mailrouter-office365`.

## 1.9.2 – 2026-12-07
- Firmennamen über 50 Zeichen, die für die 3CX-Importdatei gekürzt werden, sind keine Warnung mehr, sondern eine
  Information: Das Protokoll nennt als INFO die Anzahl und die betroffenen Firmen, der Lauf bleibt „erfolgreich“, und
  die Statusseite zeigt einen grauen Hinweis statt eines gelben.

## 1.9.1 – 2026-12-07
- Die Feldzuordnung steht jetzt direkt im Reiter der jeweiligen Quelle: die SuperOffice-Zuordnung unter
  **SuperOffice-Daten**, die Zuordnung der Importdatei unter **Datei-Import-Daten**. Der eigene Reiter
  *Feldzuordnung* entfällt; die Karte *Bereinigung der Daten* steht jetzt unter *Synchronisation*.

## 1.9.0 – 2026-12-07
- **Menü umgebaut**: Der Datei-Import ist keine eigene Seite mehr, sondern der Reiter **Datei-Import-Daten** unter
  *Konfiguration* (Hochladen, aktuelle Datei mit Vorschau, Schlüsselspalte). Der Reiter *Datenquelle* heißt jetzt
  **SuperOffice-Daten**. Der alte Pfad `/import` leitet auf den neuen Reiter weiter.
- Die Auswahl der Datenquelle ist aufgeteilt: *Synchronisation → Datenquelle* wählt **SuperOffice** oder
  **Importdatei**, *SuperOffice-Daten → Abfrageart* wählt **Selektion** oder **Archiv**. Dadurch sind die
  SuperOffice-Einstellungen auch dann sichtbar und bearbeitbar, wenn gerade die Importdatei die Quelle ist.
  Neu in der Konfiguration: `superoffice.query_mode` (wird beim Laden aus `source_mode` übernommen).

## 1.8.0 – 2026-12-07
- **Getrennte Feldzuordnung für SuperOffice und Importdatei**: Unter *Feldzuordnung* gibt es zwei Tabellen,
  verwendet wird die der gewählten Datenquelle (Hinweis „aktiv“). Ein Wechsel der Quelle überschreibt die andere
  Zuordnung nicht mehr; der automatische Vorschlag beim Hochladen füllt nur die Datei-Zuordnung.
- Umstellung bestehender Konfigurationen beim Laden: Die bisherige gemeinsame Zuordnung wird der Quelle zugeordnet,
  zu deren Spalten sie passt. Passt sie nicht zu den SuperOffice-Spalten (z. B. noch `{Vorname}` aus der
  Excel-Datei), bekommt SuperOffice die Standard-Zuordnung der Selektion/des Archivs – bitte einmal prüfen und speichern.

## 1.7.4 – 2026-12-07
- Ignoriert SuperOffice den Änderungsfilter komplett (alle Mitglieder kommen zurück), merkt sich die App das für
  diese Abfrage: einmal eine Warnung, danach direkter Vollabruf ohne zusätzlichen Schlüssel-Abruf und ohne
  wiederkehrende Warnung. Nach einer Änderung der Abfrage wird der Filter erneut versucht.
- Warnung „weder Name noch Firma – übersprungen“ nennt die Quellspalten, die leer waren (z. B.
  `firstName, lastName, personContact/name`) – hilft beim Finden falscher Spaltennamen oder leerer Datensätze.

## 1.7.3 – 2026-12-07
- Löschschutz (*Kontakte löschen* und *max. Anteil gelöschter Kontakte*) steht jetzt in einem eigenen Abschnitt
  *Löschen* und ist auch beim Ziel *Importdatei* einstellbar – bisher war er dort ausgeblendet, galt aber für den
  Exchange-Abgleich. 100 % = keine Grenze, z. B. für eine einmalige Bereinigung nach einem Wechsel des Quellsystems.
- Wird das Löschen wegen der Grenze übersprungen, nennt das Lauf-Protokoll, wo sie sich ändern lässt.

## 1.7.2 – 2026-12-05
- `docker-compose.yml`: `pull_policy: build` – `docker compose up` baut das Image immer lokal und versucht nicht
  mehr, `3cx-superoffice-sync:latest` aus dem Docker Hub zu laden („pull access denied … may require 'docker login'“
  beim ersten Start ohne `--build`).

## 1.7.1 – 2026-12-05
- Referenzsprache ist jetzt **Englisch**: Die Texte im Code sind englisch, die deutschen Texte stehen in
  `app/locales/de/*.json` (Schlüssel = englischer Originaltext). Voreinstellung der Oberfläche bleibt Deutsch.
  Eigene Anpassungen in `data/locales/de/*.json` verwenden entsprechend den englischen Text als Schlüssel.
- Neu abgebrochene Läufe (Neustart) werden in der eingestellten Sprache angezeigt.

## 1.7.0 – 2026-12-05
**Deutsch / English**
- Oberfläche, Meldungen, Lauf-Protokolle und Logfile wahlweise auf Deutsch oder Englisch
  (*Konfiguration → Synchronisation → Sprache / Language*). Datumsformat auf Englisch `YYYY-MM-DD HH:MM:SS`.
- Texte in Sprachdateien `app/locales/<sprache>/*.json` (Schlüssel = deutscher Originaltext); eigene Anpassungen
  ohne Neubau in `data/locales/<sprache>/*.json`.
- `tools/check_i18n.py` meldet fehlende Übersetzungen und abweichende Platzhalter.

## 1.6.1 – 2026-12-05
- Logfile (`data/logs/app.log` und `docker compose logs`): Start und **Zusammenfassung jedes Laufs** – Auslöser,
  Ergebnis, Dauer, Quelle/neu/geändert/gelöscht/unverändert/übersprungen/Fehler und die Meldung des Laufs (bei
  aktivem Exchange-Abgleich inkl. dessen Zahlen). Läufe mit Warnung bzw. Fehler stehen als WARNING bzw. ERROR im Log.

## 1.6.0 – 2026-12-05
**Adressfelder für Exchange**
- Neue Felder für die Feldzuordnung: `BusinessStreet`, `BusinessStreet2`, `BusinessPostalCode`, `BusinessCity`,
  `BusinessState`, `BusinessCountry` → geschäftliche Adresse des Exchange-Kontakts. 3CX kennt keine Adressen: Diese
  Felder gehen weder in die Importdatei noch an die 3CX-API (keine Warnungen, keine geänderten Prüfsummen für 3CX).
- Vorlagen für Selektion und Archiv „Person“ enthalten die Firmenadresse (`postAddress/line1`, `postAddress/line2`,
  `postAddress/zip`, `postAddress/city`, `postAddress/state`, `country` bzw. mit `personContact/` davor).
- Datei-Import schlägt Adressspalten (Straße, PLZ, Ort, Bundesland, Land) automatisch vor.
- Statusseite: Knopf heißt jetzt einheitlich *Synchronisieren*.
- Hinweis: Beim ersten Lauf nach dem Update werden alle Exchange-Kontakte einmal aktualisiert (Adresse hinzugekommen).

## 1.5.1 – 2026-12-04
- Exchange: neue Option *Standard-Kontaktordner der Mailbox verwenden*. Der Ordner wird sprachunabhängig als
  Standardordner angesprochen (egal ob er „Kontakte“, „Contacts“ oder anders heißt); der Name des eigenen Ordners
  bleibt gespeichert. Ein leerer Ordnername ist ohne diese Option nicht mehr zulässig.

## 1.5.0 – 2026-12-04
**Abgleich mit einer Shared-Mailbox in Exchange Online**
- Neuer Tab *Exchange* in der Konfiguration: Shared-Mailbox, Kontaktordner (Standard `SuperOffice`, wird angelegt),
  Tenant-ID, Client-ID und geheimer Clientschlüssel (verschlüsselt gespeichert), Knopf *Exchange testen*.
- Jeder Lauf überträgt die Kontakte zusätzlich per Microsoft Graph in den Ordner: neu, geändert, gelöscht – mit
  derselben Bereinigung, denselben Regeln für Übersprungene und demselben Löschschutz wie für 3CX.
- Automatische Feldzuordnung (Name, Firma, Position, Abteilung, E-Mail, alle Telefonfelder inkl. Fax/Pager).
- Zuordnung über eine erweiterte Eigenschaft am Kontakt; nur geänderte Kontakte werden geschrieben, von Hand
  angelegte Kontakte bleiben unberührt. Doppelte Kontakte der App werden entfernt.
- Drosselung durch Microsoft (429/503) wird mit `Retry-After` abgewartet; max. 4 gleichzeitige Anfragen.
- Testlauf zeigt auch die Exchange-Änderungen, ohne etwas zu schreiben.

## 1.4.0 – 2026-12-04
**Rufnummern-Bereinigung und Versionierung**
- Rufnummern werden **immer** bereinigt statt den Datensatz zu überspringen: ungültige Zeichen (Buchstaben,
  `Tel.:`, `(privat)` …) werden entfernt, `0049 …` wird zu `+49 …`, `(0)` nach der Landesvorwahl entfällt,
  bei mehreren Nummern in einem Feld (`;` `,` `|` „oder“) zählt die erste.
- *Rufnummern kompakt schreiben* steuert jetzt nur noch, ob zusätzlich alle Trennzeichen entfernt werden
  (`+49 (0)211 12-34` → `+492111234`).
- Kontakte, die mangels gültiger Nummer übersprungen werden, stehen mit Namen und Quellwerten im Lauf-Protokoll.
- Versionsnummer unten auf jeder Seite und in der ersten Protokollzeile beim Start; dieses Changelog.
- CSS/JS-URLs tragen die Version (`?v=…`), damit Browser nach einem Update die neuen Dateien laden.

## 1.3.1 – 2026-12-04
- Statistik beim Ziel Importdatei: echte Zahlen für neu / geändert / entfernt / unverändert statt „alle neu“
  (Vergleich mit dem Inhalt der zuletzt erzeugten Datei; der erste Lauf legt den Ausgangsstand an).
- Änderungsabruf vergleicht die geladenen Datensätze inhaltlich mit dem gespeicherten Stand.

## 1.3.0 – 2026-12-04
- Konfiguration in **Tabs** gegliedert (Synchronisation, Datenquelle, SuperOffice, Zuordnung, Protokoll);
  Links wie `/config#webhook` öffnen den passenden Tab, ein ungültiges Feld öffnet seinen Tab.
- Cache-Busting für CSS und JS.

## 1.2.0 – 2026-12-04
- Protokoll: Zeitstempel auf jeder Zeile (Zeitzone aus `TZ`), Zugriffe mit der echten Client-IP aus
  `X-Forwarded-For` statt der Docker-IP.
- Rotierende Logdatei `data/logs/app.log` (Standard 5 Dateien à 30 MB, einstellbar); Rotation auch für die
  Container-Ausgabe (`DOCKER_LOG_MAX_SIZE` / `DOCKER_LOG_MAX_FILES`).

## 1.1.2 – 2026-12-04
- README: externes Docker-Netzwerk `backend` und Reverse Proxy dokumentiert.

## 1.1.1 – 2026-12-04
- `docker-compose.yml`: `networks`-Block auf oberster Ebene.

## 1.1.0 – 2026-12-04
**Abruf nach den Empfehlungen von SuperOffice**
- Paging mit `$orderby` auf den Primärschlüssel, `$top`/`$skip` mit mindestens 1000 Datensätzen je Seite.
- Änderungsabruf: nur neue/geänderte Datensätze laden, Vollabgleich nach Zeitplan oder per Knopf.
- Webhooks (Person/Firma geändert) lösen einen Lauf aus, mit Signaturprüfung.

## 1.0.0 – 2026-12-04
- Erste Version: Abgleich einer SuperOffice-Selektion, Archivabfrage oder Importdatei mit dem 3CX-Telefonbuch
  (Importdatei oder API), Weboberfläche mit Status, Historie und Konfiguration, Anmeldung, Zugriffsliste,
  Bereinigung von Rufnummern und E-Mail-Adressen, optionale Aufteilung der CSV-Datei.
