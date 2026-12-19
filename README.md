# SuperOffice → 3CX Telefonbuch-Sync

> [!WARNING]
> **Hobbyprojekt – Nutzung auf eigenes Risiko, kein Support.**
> Dieser Sync ist ein privates Hobbyprojekt. Wer ihn installiert, betreibt oder forkt, tut das **ganz auf eigenes
> Risiko** – die App bekommt API-Zugriff auf SuperOffice und auf die 3CX (optional auch auf eine Shared-Mailbox in
> Exchange Online) und kann Kontakte im 3CX-Telefonbuch bzw. im Kontaktordner anlegen, ändern und löschen. Es gibt
> **keine Gewährleistung und keinen Support**: Ich kann und werde keine Fragen beantworten, nicht bei der
> Installation helfen und Fehler nicht auf Anfrage beheben.
> Bitte zuerst in einer unkritischen Testumgebung ausprobieren, bevor die App an ein produktives Telefonbuch darf.
>
> **Echte Sicherheitslücke gefunden?** Über einen Hinweis bin ich sehr dankbar – bitte vertraulich über
> *Security → Report a vulnerability* auf GitHub melden (siehe [SECURITY.md](SECURITY.md)), nicht als öffentliches
> Issue.

Synchronisiert eine SuperOffice-Selektion (oder eine Archiv-Abfrage) regelmäßig in das
**Firmen-Telefonbuch** einer 3CX V20 (on premises). Mit Webinterface für Status, Historie und Konfiguration.

- Läuft als Docker-Container (Ubuntu + Docker Compose)
- Einweg-Sync SuperOffice → 3CX: anlegen, ändern, löschen
- Nur Kontakte, die die App selbst angelegt hat, werden geändert/gelöscht; manuell gepflegte 3CX-Kontakte bleiben unberührt
- Löschschutz: Würde ein Lauf mehr als X % der Kontakte löschen (z. B. weil die Selektion versehentlich leer ist), wird nicht gelöscht. Einstellbar unter *Konfiguration → Synchronisation → Löschen* (3CX-API und Exchange); 100 % = keine Grenze, z. B. für eine einmalige Bereinigung nach einem Wechsel des Quellsystems
- Rufnummern werden immer bereinigt: ungültige Zeichen (Buchstaben, `Tel.:`, `privat` …) entfallen,
  `0049 211 …` → `+49 211 …`, `(0)` nach der Landesvorwahl entfällt, bei mehreren Nummern in einem Feld
  (getrennt durch `;` `,` `|` oder „oder“) zählt die erste. Optional zusätzlich kompakt nur Ziffern
  (`+49 (0)211 12-34` → `+492111234`). Kontakte ohne gültige Nummer werden – falls eingestellt – übersprungen
  und mit Grund im Lauf-Protokoll aufgeführt.
- Bereinigung (abschaltbar): E-Mail-Adressen
  (`Max Muster <max@firma.de>` → `max@firma.de`, `mailto:` entfernt, bei mehreren Adressen die erste;
  ohne erkennbare Adresse bleibt das Feld leer)
- Optional zusätzlich: Abgleich der Kontakte mit einem Kontaktordner einer **Shared-Mailbox in Exchange Online**
  (Microsoft Graph), siehe [Abgleich mit einer Shared-Mailbox](#abgleich-mit-einer-shared-mailbox-exchange-online)
- Testlauf-Funktion (zeigt, was passieren würde, ohne etwas zu ändern)
- Login mit einem Benutzer aus der `.env`; Passwort nur als PBKDF2-SHA256-Hash (600 000 Iterationen) gespeichert
- API-Secrets (SuperOffice, 3CX, Exchange) liegen verschlüsselt (Fernet) im Datenordner
- Zugriffsliste: Webinterface nur von erlaubten IP-Adressen, Netzen oder DNS-Namen erreichbar (`data/access.txt`)

## Installation

Der Container hängt im **externen Docker-Netzwerk `backend`**, das vorher einmalig angelegt werden muss
(siehe [Docker-Netzwerk und Reverse Proxy](#docker-netzwerk-und-reverse-proxy)):

```bash
docker network create backend

git clone <repo> 3cx-superoffice-sync && cd 3cx-superoffice-sync
cp .env.example .env
docker compose build

# Passwort-Hash erzeugen (fragt das Passwort ab) und in .env eintragen
docker compose run --rm -it sync python -m app.hashpw

# Geheimen Schlüssel erzeugen und in .env eintragen
docker compose run --rm sync python -m app.hashpw --secret

docker compose up -d
```

Danach ist das Webinterface unter `http://<server>:8081` erreichbar
(Port änderbar über `WEB_PORT` in der `.env`).

**Empfehlung:** Das Webinterface hinter einen Reverse Proxy mit HTTPS stellen (z. B. Caddy, Traefik, nginx)
und dann `COOKIE_SECURE=true` setzen. Den Port 8081 nicht direkt ins Internet freigeben.

Alle Daten liegen im Ordner **`./data`** neben der `docker-compose.yml` (`/data` im Container):
`config.json`, `sync.db` (Historie und Zuordnungstabelle), `import/` (hochgeladene Datei) und `access.txt`.
Eine Sicherung dieses Ordners genügt.

### Docker-Netzwerk und Reverse Proxy

In der `docker-compose.yml` steht `networks` bewusst **zweimal**:

```yaml
services:
  sync:
    container_name: 3cx-superoffice-sync
    networks: [backend]      # 1. Der Dienst wird an das Netzwerk "backend" angeschlossen
    …

networks:                    # 2. Oberste Ebene: "backend" ist ein externes, bereits vorhandenes Netzwerk
  backend:
    external: true
```

Der zweite Block muss auf oberster Ebene stehen (nicht eingerückt unter dem Dienst). Er sorgt dafür, dass Docker
Compose das Netzwerk nicht selbst anlegt, sondern ein vorhandenes verwendet. Fehlt das Netzwerk, bricht
`docker compose up` mit `network backend declared as external, but could not be found` ab. Daher einmalig:

```bash
docker network create backend
```

Der **Reverse Proxy muss im selben Netzwerk `backend` laufen**. Dann erreicht er die App über den
Docker-internen DNS-Namen **`3cx-superoffice-sync`** (= `container_name`) auf dem internen Port **8080**,
z. B.:

- nginx: `proxy_pass http://3cx-superoffice-sync:8080;`
- Caddy: `reverse_proxy 3cx-superoffice-sync:8080`
- Traefik: Router/Service mit `http://3cx-superoffice-sync:8080` bzw. Label `traefik.http.services.<name>.loadbalancer.server.port=8080`

Den Proxy z. B. in dessen eigener `docker-compose.yml` ebenfalls mit `networks: [backend]` und
`networks: { backend: { external: true } }` anschließen oder einen laufenden Proxy-Container nachträglich
verbinden: `docker network connect backend <proxy-container>`.

Hinweise:
- Der Proxy muss `X-Forwarded-For` setzen. Docker-Netzwerke liegen standardmäßig in `172.16.0.0/12`, was
  `TRUSTED_PROXIES` bereits abdeckt; nur bei abweichenden Adressbereichen dort eintragen
  (siehe [Client-IP hinter dem Proxy](#client-ip-hinter-dem-proxy)).
- Läuft der Zugriff nur noch über den Proxy, kann der Abschnitt `ports:` entfallen – dann ist die App vom Host
  bzw. Netzwerk aus nicht mehr direkt über Port 8081 erreichbar.
- Nach außen genügt für SuperOffice-Webhooks der Pfad `/webhook/superoffice` (siehe unten); die Weboberfläche
  selbst sollte nur intern erreichbar sein.

## Zugriffsliste (erlaubte Adressen)

Unter **Zugriff** lässt sich festlegen, von wo das Webinterface überhaupt benutzt werden darf. Alle anderen erhalten
„Zugriff verweigert“ – noch vor der Anmeldeseite. Erlaubt sind:

- einzelne IP-Adressen (`203.0.113.7`), auch IPv6
- Netze in CIDR-Schreibweise (`192.168.10.0/24`)
- **DNS-Namen** (`home.dyndns.org`) – werden jede Minute aufgelöst und sofort, wenn sich eine unbekannte Adresse
  meldet. Dynamische Adressen funktionieren also. Ist ein Name vorübergehend nicht auflösbar, bleiben seine letzten
  Adressen eine Stunde gültig.

Die Liste wird als Textdatei **`data/access.txt`** gespeichert und kann mit jedem Editor bearbeitet werden – auch bei
gestopptem Container. Änderungen gelten nach wenigen Sekunden, ohne Neustart:

```
enabled: yes
192.168.10.0/24          # Büronetz
203.0.113.7              # einzelne Adresse
admin-home.dyndns.org    # Admin von zu Hause
```

`enabled: no` oder eine leere Liste bedeutet: keine Einschränkung. Beim Speichern im Webinterface wird eine Liste
abgelehnt, die die eigene aktuelle Adresse aussperren würde („+ Meine Adresse“ fügt sie hinzu).
**Trotzdem ausgesperrt?** Auf dem Server `data/access.txt` bearbeiten (eigene Adresse ergänzen oder `enabled: no`).
Der Docker-Healthcheck `/healthz` ist immer erreichbar.

### Client-IP hinter dem Proxy

Hinter einem Reverse Proxy wird die Adresse aus dessen `X-Forwarded-For`- (bzw. `X-Real-IP`-) Header geprüft –
aber nur, wenn die Anfrage tatsächlich von einem vertrauenswürdigen Proxy kommt. Von allen anderen werden diese Header
verworfen, sonst könnte jeder seine Adresse fälschen. Standardmäßig vertraut werden Loopback und die Docker-Netze
(`127.0.0.1/8, ::1, 172.16.0.0/12`), also ein Proxy auf dem Docker-Host oder in einem anderen Container.
**Wichtig:** Der Standard ist bequem, aber großzügig. Kommt ein Zugriff über Dockers eigene Port-Weiterleitung
(z. B. per IPv6 auf den freigegebenen Port), sieht die App als Absender die Gateway-Adresse des Docker-Netzes –
und die liegt im vertrauten Bereich. Ein solcher Client könnte dann per `X-Forwarded-For` eine beliebige Adresse
vortäuschen und die Zugriffsliste umgehen. Deshalb `TRUSTED_PROXIES` gezielt setzen: nur die Adresse des eigenen
Proxys, oder `none`, wenn es keinen gibt. Läuft der Zugriff nur über den Proxy, zusätzlich den Abschnitt `ports:`
entfernen. Ist `TRUSTED_PROXIES` nicht gesetzt, schreibt die App beim Start eine Warnung ins Protokoll.

Welche Adresse einzutragen ist, steht im Protokoll: Bei der ersten Anfrage über einen Proxy meldet die App
„Anfragen kommen über den Proxy 172.18.0.5 …“ und – solange `TRUSTED_PROXIES` fehlt – den passenden Eintrag
(`TRUSTED_PROXIES=nginx-proxy`, bzw. die IP, wenn Docker keinen Containernamen liefert). Schickt ein nicht vertrauter Rechner `X-Forwarded-For`, steht dessen Adresse
ebenfalls mit Eintragsvorschlag im Protokoll (`docker compose logs`).

Läuft der Proxy als eigener Container im selben Docker-Netz, am besten dessen **Containernamen** eintragen. Container-IPs
sind nicht fest – nach einem Neustart oder `docker compose up -d` kann der Proxy eine andere Adresse bekommen. Der Name
wird über Dockers internes DNS aufgelöst, jede Minute aktualisiert und bei einer Anfrage von unbekannter Adresse nach
spätestens 10 Sekunden neu aufgelöst:

```
TRUSTED_PROXIES=nginx-proxy
```

Läuft der Proxy woanders, dessen IP (oder Hostnamen) eintragen, mehrere Einträge kommagetrennt:

```
TRUSTED_PROXIES=192.168.10.5
```

Zeigt die Seite *Zugriff* unter „Ihre Adresse“ die Adresse des Proxys statt Ihrer eigenen, fehlt dieser Eintrag
(oder der Proxy setzt keinen `X-Forwarded-For`-Header).

## Einrichtung SuperOffice

Für einen Hintergrunddienst wird ein **System User** benötigt:

1. Im [SuperOffice Developer Portal](https://dev.superoffice.com) eine Anwendung registrieren
   (Server-zu-Server / System User). Als **Redirect-URI** genau die URL eintragen, die im Webinterface unter
   *Konfiguration → SuperOffice → Redirect-URI* angezeigt wird, z. B. `https://sync.firma.de/oauth/callback`.
2. Von SuperOffice erhalten Sie **Client-ID** (Application ID), **Client-Secret** (Application Token) und den
   **Private Key** der Anwendung (XML `<RSAKeyValue>` oder PEM).
   Neue Anwendungen sind zunächst nur für die Entwicklungsumgebung (`sod`) freigeschaltet; für den
   Produktivmandanten (`online`) muss die Freigabe bei SuperOffice beantragt werden.
3. Im Webinterface eintragen: Umgebung, Anmeldemodus *System User*, Client-ID, Client-Secret, Private Key → **Speichern**.
4. **„Mit SuperOffice verbinden …“** klicken und sich als **SuperOffice-Administrator** anmelden und zustimmen.
   Die App übernimmt dabei automatisch den **Mandanten** (`Cust…`) und den **System User Token**.
5. **„SuperOffice testen“** – es werden die gelieferten Spalten und eine Vorschau angezeigt.

Alternativ: Modus *OAuth Refresh Token*. Ablauf wie oben, aber ohne Private Key; der Sync läuft dann mit
den Rechten des Benutzers, der sich bei „Mit SuperOffice verbinden“ anmeldet.

### Datenquelle

Unter *Konfiguration → Synchronisation → Datenquelle* wird gewählt, ob die Kontakte aus **SuperOffice** (über die
API) oder aus einer **Importdatei** kommen. Die Einstellungen dazu stehen in den Reitern **SuperOffice-Daten**
(Abfrageart, Selektion/Archiv, Spalten, Änderungsabruf) und **Datei-Import-Daten** (Hochladen, Vorschau,
Schlüsselspalte). Beide bleiben gespeichert, auch wenn gerade die andere Quelle aktiv ist.

- **Selektion** (empfohlen): Eine Selektion mit Zieltabelle *Person* anlegen (statisch oder dynamisch)
  und deren ID eintragen. Die Selektion lässt sich in SuperOffice jederzeit anpassen, ohne die App anzufassen.
- **Archiv-Abfrage**: Provider (z. B. `Person`) und OData-`$filter` frei angeben.

Die abzurufenden Spalten und die Feldzuordnung sind frei konfigurierbar. In der Zuordnung werden
Platzhalter verwendet, z. B. `{firstName} {lastName}` oder `{personContact/name}`.
SuperOffice und die Importdatei haben **getrennte Feldzuordnungen** (Spaltennamen der Selektion bzw.
Spaltenüberschriften der Datei); verwendet wird die der gewählten Datenquelle. So bleiben beim Wechsel der Quelle
beide erhalten. Die Zuordnung steht jeweils im Reiter der Quelle: *SuperOffice-Daten* bzw. *Datei-Import-Daten*.
Mit **„SuperOffice testen“** sehen Sie die tatsächlich gelieferten Spalten und eine Vorschau der 3CX-Kontakte.

### Abruf nach den Empfehlungen von SuperOffice

- **Sortiert und seitenweise:** Jeder Abruf ist nach der Schlüsselspalte sortiert (`$orderby=personId`) und wird
  mit `$top`/`$skip` in Seiten geladen (*Seitengröße*, 250–5000, Standard 1000).
- **Nur Änderungen laden (Änderungsabruf, Standard: an):** Die App speichert den zuletzt geladenen Stand in `data/`.
  Danach werden nur noch
  1. die Schlüssel aller Mitglieder (eine Spalte, für Zu- und Abgänge) und
  2. die vollständigen Datensätze, deren Person oder Firma seit dem letzten Abruf geändert wurde
     (`personUpdatedDate`/`updatedDate`, Filter `… after 'Datum'`) geladen.
  Die Werte enthalten zwar die Uhrzeit (z. B. `2026-12-04T23:15:10`), aber keine Zeitzone, und der Filter
  `after` arbeitet laut SuperOffice-Doku bei diesen Spalten (Typ *date*) tageweise. Deshalb wird mit Puffer ab dem
  Vortag des letzten Abrufs geladen. Welche Datensätze sich wirklich geändert haben, ermittelt die App durch
  inhaltlichen Vergleich mit dem gespeicherten Stand – die Zahlen „neu/geändert“ im Protokoll sind also exakt.
- **Vollabruf** (alles neu laden) erfolgt automatisch beim ersten Lauf, nach Änderungen an der Abfrage, wenn neue
  Mitglieder ohne Änderungsdatum auftauchen (z. B. zu einer statischen Selektion hinzugefügt), wenn SuperOffice den
  Filter ablehnt, und spätestens alle *n* Stunden (Standard 24) zur Sicherheit. Auf der Statusseite gibt es
  zusätzlich den Knopf **„Vollabgleich“**.
- **Ignoriert SuperOffice den Filter komplett** (alle Mitglieder kommen zurück, auch unveränderte), merkt sich die
  App das: Es gibt einmal eine Warnung, danach lädt jeder Lauf direkt alles (ohne den zusätzlichen Schlüssel-Abruf).
  Nach einer Änderung der Abfrage, z. B. der Änderungsdatum-Spalten, wird der Filter erneut versucht.

### Webhook statt Abfrage nach Zeitplan

Optional benachrichtigt SuperOffice die App bei neuen, geänderten oder gelöschten Personen und Firmen
(`person.created/changed/deleted`, `contact.changed/deleted`). Die App sammelt die Ereignisse eine kurze Wartezeit lang
(Standard 60 s) und startet dann einen Änderungsabruf.

Voraussetzungen:
- Die App ist unter einer **öffentlichen HTTPS-Adresse mit gültigem Zertifikat** erreichbar. Es genügt, nur den Pfad
  `/webhook/superoffice` (POST) über den Reverse Proxy freizugeben. Dieser Pfad ist von der Zugriffsliste ausgenommen,
  weil SuperOffice von wechselnden Adressen aufruft; jede Anfrage wird stattdessen über die HMAC-SHA256-Signatur
  (`X-SuperOffice-Signature`) mit einem nur der App und SuperOffice bekannten Secret geprüft. Ohne registrierten
  Webhook antwortet der Pfad mit 404.
- Die SuperOffice-Anwendung hat Zugriff auf Webhooks. Laut SuperOffice ist das in CRM Online nicht standardmäßig
  freigeschaltet und muss für die Anwendung **beantragt** werden.

Einrichtung: *Konfiguration → SuperOffice – Webhook* → öffentliche URL (z. B. `https://sync.firma.de`) eintragen →
**Speichern** → **„Webhook bei SuperOffice registrieren“**. SuperOffice schickt dabei sofort einen Testaufruf; schlägt
der fehl, wird die Registrierung abgelehnt. Mit **„Webhook-Status abfragen“** sehen Sie Zustand, Aufrufe und Fehler.
Nach 9 Fehlschlägen in Folge deaktiviert SuperOffice den Webhook – dann erneut registrieren.

Für Selektionen selbst gibt es keine Webhook-Ereignisse. Wer in eine **statische** Selektion aufgenommen oder daraus
entfernt wird, erkennt deshalb weiterhin nur der Zeitplan – dessen Intervall kann mit Webhook aber deutlich länger
sein (z. B. alle paar Stunden).

## Alternative ohne SuperOffice-API: Datei-Import

Wenn (noch) keine registrierte SuperOffice-Anwendung vorhanden ist:

1. In SuperOffice die Selektion öffnen, die gewünschten Spalten einblenden (Vorname, Nachname, Firma, Telefon,
   Mobil, E-Mail …, möglichst auch die **Personen-ID**) und die Liste nach Excel exportieren.
2. Im Webinterface unter *Konfiguration →* **Datei-Import-Daten** die `.xlsx`- oder `.csv`-Datei hochladen. Beim ersten Mal
   „Feldzuordnung automatisch vorschlagen“ anhaken und die Vorschau prüfen. Der Vorschlag landet in der
   Feldzuordnung der Importdatei, die SuperOffice-Zuordnung bleibt unverändert.
3. Synchronisieren (Haken „sofort synchronisieren“ oder auf der Statusseite).

Für Aktualisierungen einfach einen neuen Export hochladen – Änderungen werden übernommen, nicht mehr enthaltene
Personen in 3CX gelöscht (mit Löschschutz). Ohne ID-Spalte werden Kontakte über Vorname/Nachname/Firma/E-Mail
erkannt; eine Namensänderung führt dann zu Löschen + Neuanlage.
Tipp: Rufnummern in Excel als Text formatieren, sonst gehen führende `0` bzw. `+` verloren.

**Späterer Wechsel auf die API:** Unter *Konfiguration → Wartung* zuerst die von der App angelegten Kontakte
entfernen, dann die Datenquelle umstellen – sonst entstehen Duplikate.

## Ziel „Importdatei“ (ohne 3CX-API) – Standard

Die 3CX Configuration API steht nicht in jeder 3CX-Edition zur Verfügung. Deshalb ist das Standardziel
(*Konfiguration → Synchronisation → Ziel*) eine **CSV-Datei im Importformat des 3CX-Firmentelefonbuchs**:

- Jeder Lauf (automatisch oder „Synchronisieren“) erzeugt die Datei neu.
- Download auf der Statusseite: **3cx-telefonbuch.csv**.
- Format exakt wie die offizielle 3CX-Beispieldatei (`ImportCompanyPhonebookSampleV20.csv`): Komma-getrennt,
  UTF-8 ohne BOM, Windows-Zeilenenden, Kopfzeile
  `FirstName,LastName,Company,Mobile,Mobile2,Home,Title,Business,Business2,Email,Other,BusinessFax,Department,Pager`.
- Zuordnung: `CompanyName` → `Company`, `Mobile2` (Mobilnummer) → `Mobile`; alle anderen Felder heißen gleich.
- Firmennamen werden auf 50 Zeichen gekürzt (längere lehnt der 3CX-Import laut Forum ab).
- Optional zusätzlich Teildateien (große Dateien können den Import hängen lassen): unter *Konfiguration →
  Synchronisation* ein-/ausschaltbar, Limit „Einträge pro Teildatei“ frei wählbar (Standard: an, 500).
  Die Gesamtdatei wird immer erzeugt.

**Import in 3CX:** Admin-Konsole → Kontakte/Telefonbuch → *Importieren* → Datei wählen (Firmentelefonbuch oder Abteilung).
Vor einem erneuten Import die zuvor importierten Kontakte löschen, sonst können Duplikate entstehen.
Hinweis aus dem 3CX-Forum: In der SMB-Edition gibt es kein Firmentelefonbuch.

## Einrichtung 3CX (V20) – nur für Ziel „direkt per API“

1. In der 3CX-Admin-Konsole unter *Integrationen → API* auf **„+ Hinzufügen“** klicken.
2. Eine **Client-ID** frei vergeben (z. B. `superoffice-sync`), den Haken **„3CX Configuration API Access“** setzen,
   Abteilung und Rolle wählen (Rolle mit Schreibrecht auf das Firmen-Telefonbuch, z. B. *System Admin*) → Speichern.
3. Der **API-Key** wird nur einmal angezeigt – sofort kopieren.
4. Im Webinterface die 3CX-URL so eintragen, wie die Admin-Konsole aufgerufen wird (z. B. `https://pbx.firma.de:5001`),
   dazu Client-ID und API-Key → **Speichern** → **„3CX testen“**.

Hinweise: Die Configuration API setzt je nach 3CX-Version eine entsprechende Lizenz voraus (z. B. Enterprise).
Bei einem selbstsignierten Zertifikat „TLS-Zertifikat prüfen“ deaktivieren.

Verwendete 3CX-Felder: `FirstName`, `LastName`, `CompanyName`, `Title`, `Department`, `Email`,
`Business`, `Business2`, `Mobile2`, `Home`, `Home2`, `BusinessFax`, `Other`, `Pager`.

## Abgleich mit einer Shared-Mailbox (Exchange Online)

Zusätzlich zu 3CX kann die App dieselben Kontakte in einen Kontaktordner einer Shared-Mailbox in Microsoft 365
übertragen (anlegen, ändern, löschen). Einstellungen unter *Konfiguration → Exchange*.

- Übertragen werden genau die Kontakte, die auch nach 3CX gehen – mit derselben Bereinigung, denselben Regeln für
  übersprungene Datensätze und demselben Löschschutz (*Kontakte löschen* / *max. Anteil*).
- Ziel ist ein eigener Kontaktordner (Standard `SuperOffice`, wird beim ersten Lauf angelegt) oder – per Haken
  *Standard-Kontaktordner der Mailbox verwenden* – der normale Kontaktordner. Dieser wird über Microsoft Graph
  direkt als Standardordner angesprochen, also unabhängig von seinem Namen in der Sprache der Mailbox
  („Kontakte“, „Contacts“ …). Von Hand gepflegte Kontakte darin bleiben unberührt.
- Jeder von der App angelegte Kontakt trägt seinen SuperOffice-Schlüssel und eine Prüfsumme als erweiterte
  Eigenschaft. Daran erkennt die App ihre Kontakte (auch nach Verlust von `data/`) und schreibt nur geänderte.
  **Von Hand angelegte Kontakte im Ordner werden nie geändert oder gelöscht.** Änderungen, die jemand in Outlook an
  einem synchronisierten Kontakt vornimmt, werden bei der nächsten Änderung in SuperOffice überschrieben.
- Felder werden automatisch zugeordnet (die Tabelle steht auch im Tab *Exchange*):

  | 3CX-Feld | Exchange-Kontakt |
  |---|---|
  | `FirstName`, `LastName` | Vorname, Nachname; Anzeigename „Vorname Nachname“ (ohne Namen: Firma) |
  | `CompanyName`, `Title`, `Department` | Firma, Position, Abteilung |
  | `Email` | E-Mail |
  | `Business`, `Business2` | Telefon geschäftlich, Telefon geschäftlich 2 |
  | `Mobile2` | Mobiltelefon |
  | `Home`, `Home2` | Telefon privat, Telefon privat 2 |
  | `BusinessFax`, `Other`, `Pager` | Fax geschäftlich, Weiteres Telefon, Pager |
  | `BusinessStreet`, `BusinessStreet2` | Straße geschäftlich (zwei Zeilen) |
  | `BusinessPostalCode`, `BusinessCity` | PLZ, Ort geschäftlich |
  | `BusinessState`, `BusinessCountry` | Bundesland, Land/Region geschäftlich |

- **Adressfelder** (`Business…` oben) gibt es nur in Exchange; 3CX kennt keine Adressen, sie gehen weder in die
  Importdatei noch an die 3CX-API. Sie werden wie die übrigen Felder in der Feldzuordnung (Reiter *SuperOffice-Daten* bzw. *Datei-Import-Daten*) belegt. Spalten für die
  **Firmenadresse** (laut [SuperOffice-Doku](https://docs.superoffice.com/en/api/archive-providers/reference/contactpersonstaticselectionv2)):

  | Feld | Personen-Selektion | Archiv „Person“ |
  |---|---|---|
  | `BusinessStreet` | `postAddress/line1` | `personContact/postAddress/line1` |
  | `BusinessStreet2` | `postAddress/line2` | `personContact/postAddress/line2` |
  | `BusinessPostalCode` | `postAddress/zip` | `personContact/postAddress/zip` |
  | `BusinessCity` | `postAddress/city` | `personContact/postAddress/city` |
  | `BusinessState` | `postAddress/state` | `personContact/postAddress/state` |
  | `BusinessCountry` | `country` | `personContact/country` |

  Das ist die **Postanschrift** der Firma; für die Besuchsadresse `streetAddress/…` statt `postAddress/…` verwenden
  (die Adresse der Person selbst wäre `personAddress/…`). Die Spalten müssen zusätzlich unter *SuperOffice-Daten → Spalten*
  eingetragen sein; der Knopf *Standardspalten und -zuordnung für diese Quelle einsetzen* (Reiter *SuperOffice-Daten*) trägt
  beides ein. *Datenquelle testen* zeigt, ob SuperOffice die Spalten liefert.

- Fehler beim Exchange-Abgleich beeinträchtigen den 3CX-Teil nicht; der Lauf wird dann als Warnung/Fehler markiert.
- Microsoft drosselt bei vielen Änderungen; die App wartet dann automatisch (`Retry-After`). Der erste Lauf mit
  mehreren Tausend Kontakten kann deshalb einige Minuten dauern.

### Einrichtung in Microsoft 365

1. **Entra ID → App-Registrierungen → Neue Registrierung** (Name z. B. `3CX-SuperOffice-Sync`, nur dieses
   Verzeichnis, keine Umleitungs-URI). *Anwendungs-ID (Client-ID)* und *Verzeichnis-ID (Tenant-ID)* notieren.
2. **Zertifikate & Geheimnisse → Neuer geheimer Clientschlüssel** – den *Wert* sofort kopieren.
   Ablaufdatum notieren und den Schlüssel rechtzeitig erneuern.
3. Zugriff auf die Mailbox erteilen – **empfohlen: RBAC für Anwendungen**, beschränkt auf diese eine Mailbox
   (Exchange Online PowerShell; die Objekt-ID steht unter *Unternehmensanwendungen* bei der App):

   ```powershell
   Connect-ExchangeOnline
   New-ServicePrincipal -AppId <Client-ID> -ObjectId <Objekt-ID der Unternehmensanwendung> -DisplayName "3CX-SuperOffice-Sync"
   New-ManagementScope -Name "3CX-Sync Kontakte" -RecipientRestrictionFilter "PrimarySmtpAddress -eq 'kontakte@firma.de'"
   New-ManagementRoleAssignment -App <Client-ID> -Role "Application Contacts.ReadWrite" -CustomResourceScope "3CX-Sync Kontakte"
   Test-ServicePrincipalAuthorization -Identity <Client-ID> -Resource kontakte@firma.de
   ```

   In diesem Fall in Entra ID **keine** Graph-Berechtigung `Contacts.ReadWrite` erteilen – die gälte zusätzlich für
   alle Postfächer. *Alternative* (einfacher, aber mandantenweit): *API-Berechtigungen → Microsoft Graph →
   Anwendungsberechtigungen → `Contacts.ReadWrite`* und *Administratorzustimmung erteilen*.
   Neue Berechtigungen wirken teils erst nach bis zu einer Stunde.
4. In der App unter *Konfiguration → Exchange* Mailbox, Ordner, Tenant-ID, Client-ID und Schlüssel eintragen,
   Haken setzen → **Speichern** → **„Exchange testen“**. Danach einen **Testlauf** starten.

Die App braucht ausgehend HTTPS zu `login.microsoftonline.com` und `graph.microsoft.com`.

## Sprache (Deutsch / English)

Oberfläche, Meldungen und Protokolle gibt es auf Deutsch und Englisch: *Konfiguration → Synchronisation →
Sprache / Language* → Speichern (gilt sofort, auch für die Logdatei). Datumsangaben erscheinen auf Englisch als
`2026-12-05 14:30:00`.

Referenzsprache ist **Englisch** (die Texte im Code); Übersetzungen stehen in **Sprachdateien** (JSON):

- `app/locales/de/*.json` – mitgelieferte deutsche Texte, z. B. `{"Save": "Speichern", "{n} contacts": "{n} Kontakte"}`.
  Schlüssel ist jeweils der englische Originaltext; Platzhalter in `{…}` müssen erhalten bleiben. Texte für die
  Skripte im Browser beginnen mit `js:`.
- `data/locales/<sprache>/*.json` – **eigene Anpassungen auf dem Host** (gleiches Format, haben Vorrang, kein
  Neubau nötig; werden beim Speichern der Konfiguration bzw. beim Neustart neu eingelesen).
- Fehlt eine Übersetzung, erscheint der englische Text. `python tools/check_i18n.py de` listet fehlende oder
  fehlerhafte Übersetzungen auf.
- Eine weitere Sprache: Ordner `app/locales/<code>/` anlegen (Format wie `de`) und den Code in `LANGUAGES` in
  `app/i18n.py` ergänzen.

Bereits gespeicherte Lauf-Protokolle bleiben in der Sprache, in der sie entstanden sind.

## Betrieb

- *Status*: aktueller Zustand, nächster Lauf, Historie der letzten 50 Läufe (Klick zeigt das Protokoll)
- *Synchronisieren* / *Testlauf* startet einen Lauf sofort, *Vollabgleich* lädt dabei alles neu aus SuperOffice
- Protokoll: jede Zeile mit Zeitstempel (Zeitzone aus `TZ`), Zugriffe mit der echten Client-IP
  (hinter dem Reverse Proxy aus `X-Forwarded-For`, siehe [Client-IP hinter dem Proxy](#client-ip-hinter-dem-proxy)).
  - Jeder Lauf schreibt Start und Zusammenfassung ins Logfile, z. B.
    `Lauf #42 (Zeitplan) erfolgreich beendet nach 12 s – Quelle 2500, neu 3, geändert 1, … – 3CX-Importdatei erzeugt: … · Exchange: …`
    (Läufe mit Warnung/Fehler als WARNING/ERROR); die Einzelheiten stehen im Protokoll des Laufs auf der Statusseite.
  - **Logdatei** `data/logs/app.log`, rotierend: Standard 5 Dateien à max. 30 MB
    (`app.log`, `app.log.1` … `app.log.4`). Einstellbar unter *Konfiguration → Protokoll*, gilt sofort.
  - **Container-Ausgabe**: `docker compose logs -f`, ebenfalls rotierend (Standard 5 × 30 MB), einstellbar über
    `DOCKER_LOG_MAX_SIZE` / `DOCKER_LOG_MAX_FILES` in der `.env` (wirkt nach `docker compose up -d`).
  - Zugriffe auf `/healthz`, `/api/status` und `/static/` sowie erfolgreiche Monitoring-Abfragen werden nicht
    protokolliert; Query-Strings (z. B. OAuth-Codes, Monitoring-Token) ebenfalls nicht.
- Update: `git pull && docker compose build && docker compose up -d`
- Version: steht unten auf jeder Seite und beim Start in der ersten Protokollzeile; die Änderungen je Version
  stehen in [`CHANGELOG.md`](CHANGELOG.md).

### Monitoring mit PRTG

Unter *Konfiguration → Monitoring*. Die App liefert ihren Zustand und aktuelle Kennzahlen im PRTG-Format.
**PRTG holt die Daten ab** – Sensor **HTTP Daten (erweitert)** (*HTTP Data Advanced*): *Token erzeugen*, dann die
angezeigte URL verwenden, `https://<app>/api/prtg?token=…` (`&format=xml` für XML; der Token kann auch als Header
`X-Monitoring-Token` geschickt werden). Ist die Zugriffsliste aktiv, die Adresse der PRTG-Sonde unter *Zugriff*
eintragen. Ohne Token ist der Endpunkt abgeschaltet; *Neuer Token* macht die alte URL ungültig. Der Token wird
verschlüsselt gespeichert.

| Kanal | Bedeutung |
|---|---|
| Health | 0 = OK, 1 = Warnung, 2 = Fehler (mit Grenzwerten – der Sensor wird von selbst gelb / rot) |
| Automatic sync enabled, Sync running | Zeitplan an, gerade läuft ein Abgleich (1 = ja, 0 = nein) |
| Current run duration | Dauer des laufenden Abgleichs; Warnung ab 60 Minuten (hängt er?) |
| Last run result | letzter echter Abgleich (ohne Testlauf / Bereinigen): 0 OK, 1 Warnung, 2 Fehler, -1 noch keiner |
| Time since last successful sync | bei aktivem Zeitplan Fehler ab dem 3-fachen Intervall (mind. Intervall + 30 Min.) |
| Last run duration, Last run: source records / new / changed / deleted / unchanged / skipped / errors | Zahlen des letzten Abgleichs |
| Runs 24h, Failed runs 24h, Runs with warnings 24h | Abgleiche der letzten 24 Stunden |
| Contacts in target | Kontakte in 3CX (Ziel API) bzw. Einträge der Importdatei (Ziel CSV) |
| Time since last webhook event | Sekunden seit dem letzten SuperOffice-Ereignis, -1 = keins / kein Webhook |
| Errors / Warnings logged 24h | Fehler und Warnungen im Protokoll (seit dem Start, höchstens 24 h) |
| Database size | Größe der SQLite-Datenbank in MB |

**Fehler** (Health = 2): letzter Abgleich fehlgeschlagen, zu lange kein erfolgreicher Abgleich, ein Secret lässt sich
nicht entschlüsseln. **Warnung** (Health = 1): letzter Abgleich mit Warnungen (z. B. Löschsperre), fehlgeschlagene
Abgleiche in den letzten 24 h, ein Abgleich läuft länger als 60 Minuten. Die Sensor-Meldung zeigt nur den Status
(0 / 1 / 2); den Grund nennt `/api/health?token=…` im Feld `text`.
Die Kanalnamen sind unabhängig von der Spracheinstellung englisch, weil PRTG Kanäle am Namen erkennt; die
Grenzwerte übernimmt PRTG beim Anlegen der Kanäle. Für andere Werkzeuge gibt es `/api/health?token=…` – schlichtes
JSON mit `status` ok / warning / error und allen Werten, HTTP 503 bei Fehler (z. B. Uptime Kuma). `/healthz` (ohne
Token, nur `ok`) bleibt für den Docker-Healthcheck.

**Hinweis:** Wird die Schlüsselspalte geändert oder der Ordner `data` gelöscht, kennt die App ihre bereits
angelegten 3CX-Kontakte nicht mehr. Diese müssen dann einmalig in 3CX entfernt werden, sonst entstehen Duplikate.
Wird `SECRET_KEY` geändert, müssen die API-Secrets im Webinterface neu eingegeben werden.

## Lokale Entwicklung (ohne Docker)

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
export ADMIN_USERNAME=admin ADMIN_PASSWORD_HASH=... SECRET_KEY=... DATA_DIR=./data
.venv/bin/uvicorn app.main:app --port 8081
```
