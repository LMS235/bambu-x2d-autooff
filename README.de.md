# Bambu Lab X2D Auto-Off

**Sicheres Abschalten – dazu Live-Dashboard, Filament-Datenbank, Zeitraffer & Aufnahmen, NAS-Backup.**

Einen **Bambu Lab X2D** im lokalen Netz überwachen und steuern:

- **Sicheres automatisches Abschalten** über eine **Tasmota-Steckdose** nach dem Druck – erst wenn der Drucker abgekühlt ist und wirklich nichts mehr tut, nie während eines Firmware-Updates oder einer AMS-Trocknung; „Nach diesem Druck anlassen“ setzt es einmal aus
- **Live-Webinterface** (Deutsch/Englisch, hell/dunkel) – Fortschritt, „Fertig um“, Temperaturen, Düsen, AMS mit Trocknung und Restmenge, externe Spule, Druckermeldungen im Klartext – mit **Ein/Aus-Schalter** für die Steckdose
- **Filament-Datenbank** – jede Spule, die der Drucker je gesehen hat (mit oder ohne Chip), Rest in Gramm mit Ampel, Verbrauch pro Druck in Gramm und Metern direkt aus der Druckdatei, Statistik pro Monat und Jahr
- **Zeitraffer und Kamera-Aufnahmen** vom USB-Stick des Druckers – im Browser ansehen, ein ganzer Druck als ein Video, mit Modellnamen; alte volle Aufnahmen werden automatisch aufgeräumt
- **NAS-Backup** von Zeitraffern und Druckdateien, auch wenn das NAS nachts schläft
- Optionale **Pushover-Benachrichtigungen** bei fertigen, abgebrochenen oder pausierten Drucken – mit dem Grund im Klartext

🇬🇧 [English version](README.md)

> ⚠️ **Haftungsausschluss:** Dieses Projekt schaltet den Strom eines 3D-Druckers ab. Nutzung auf eigene Gefahr. Kein offizielles Projekt von Bambu Lab. Immer zuerst im Testmodus ausprobieren.

---

## Screenshots

<p>
  <img src="docs/screenshots/dashboard-en.png" alt="Webinterface während des Drucks (hell, Englisch)" width="62%">
  &nbsp;
  <img src="docs/screenshots/dashboard-de-mobile.png" alt="Webinterface am Handy, Deutsch, dunkel" width="30%">
</p>
<p>
  <img src="docs/screenshots/finished-en.png" alt="Druck fertig – Automatik zählt bis zum Abschalten herunter" width="62%">
  &nbsp;
  <img src="docs/screenshots/recordings-en.png" alt="Aufnahmen: Zeitraffer und volle Aufnahmen pro Druck" width="34%">
</p>

*Demo-Daten. Links: Druck läuft – Aus-Knopf gesperrt mit Gründen, AMS trocknet, Filament-Übersicht. Rechts: Handy, Deutsch, dunkles Design. Unten: Druck fertig, die Automatik zählt bis zum Abschalten herunter; Aufnahmen vom USB-Stick des Druckers.*

## Funktionen

- **Drucker wird nur gelesen** – lokal per MQTT, ohne Cloud; außer einer Statusabfrage werden keine Befehle an den Drucker geschickt
- **Sicheres Abschalten** – die Steckdose schaltet nur, wenn *alles* ruhig ist:
  - ein Druck wurde beobachtet und der Drucker meldet `FINISH`
  - kein Firmware-Update, kein Dateiupload, keine Kalibrierung oder andere Sonderaktion
  - das AMS trocknet nicht, keine Heizung aktiv (alle Solltemperaturen 0)
  - alle Düsen unter einer einstellbaren Temperatur (Standard 50 °C)
  - dieser Zustand hält eine einstellbare Zeit an (Standard 30 min)
  - direkt vor dem Schalten wird ein frischer Gesamtstatus abgefragt und erneut geprüft
  - **unbekannte oder fehlende Werte verhindern das Abschalten** – im Zweifel bleibt der Drucker an
- **Übersteht Neustarts** des Servers: der überwachte Druck wird gemerkt und nur fortgesetzt, wenn der Drucker noch genau diesen Auftrag meldet
- **Schaltet nie ab**, nur weil der Drucker eingeschaltet wurde – nur nach einem Druck, den das Script gesehen hat
- **Webinterface** (optional, nur LAN): Status, Fortschritt, „Fertig um“, Temperaturen, Düseninfo, AMS-Slots mit Trocknungsstatus und Restmenge (letzter bekannter Wert je Bambu-Spule bleibt erhalten, da das AMS nach dem Einschalten für unbenutzte Spulen 100 % meldet; ein kleines ↺ je Spule verwirft ihn), externe Spule, Lüfter, Licht, Speicher, WLAN, KI-Funktionen, Druckermeldungen (mit Link zur Erklärung bei Bambu Lab), Steckdose ein/aus – der Aus-Knopf nutzt dieselben Sicherheitsprüfungen, und „Nach diesem Druck anlassen“ setzt das automatische Abschalten einmalig aus (z. B. wenn gleich der nächste Druck folgt)
- **Filament-Datenbank**: jede Spule, die der Drucker je gesehen hat, Rest in Gramm mit Ampel (auch ohne Chip), Verbrauch pro Druck in g und m aus der Druckdatei, Statistik pro Monat / Jahr – siehe [Filament-Datenbank](#filament-datenbank)
- **Kamera-Aufnahmen** (optional): Der X2D nimmt jeden Druck vollständig auf dem USB-Stick auf (rund 250 MB alle 10 Minuten). Das Webinterface listet sie pro Druck mit Vorschau und spielt sie im Browser ab; ältere Aufnahmen werden automatisch gelöscht, nur die der letzten N Drucke bleiben – siehe [Aufnahmen](#aufnahmen)
- **Pushover** (optional) bei Druckende, Abbruch, Pause, Druckerfehlern und Abschalten – Priorität je Ereignis einstellbar
- **Druckerfehler im Klartext** (Deutsch/Englisch) im Webinterface und in Pushover-Nachrichten, z. B. *„Gespültes Filament hat sich im Abfallschacht angesammelt …“* – siehe [Fehlertexte](#fehlertexte)
- **Funktioniert mit jeder Tasmota-Steckdose** (getestet mit Delock 11826)
- **Hell / Dunkel / Automatisch** (Standard: wie das Gerät), im Webinterface umschaltbar
- **Deutsch und Englisch**: Webinterface mit Umschalter DE|EN (Standard: Browsersprache), Pushover-Nachrichten in der Sprache aus der `config.ini` (`[general] language`). Das Systemlog (`journalctl`) ist nur auf Deutsch.

## Getestet mit

| Komponente | Version |
|---|---|
| Drucker | Bambu Lab X2D (2 Düsen, AMS 2 Pro, externe Spule) |
| Steckdose | Delock 11826 (Tasmota) |
| Server | Ubuntu 24.04 LTS, Python 3.12, nginx 1.24 |

Andere Bambu-Modelle (X1, P1, A1, H2D …) nutzen dasselbe Protokoll und funktionieren eventuell, sind aber **nicht getestet**. Die Düsen-Zuordnung (Extruder 1 = linke Hauptdüse) und die externe Spule sind X2D-spezifisch.

## Voraussetzungen am Drucker

- Drucker und Server im selben Netz
- IP-Adresse, Seriennummer und **LAN-Zugangscode** des Druckers (Display → Netzwerk)
- Je nach Firmware sind für MQTT *LAN Only* + *Developer Mode* nötig. Im Test ging das Auslesen auch im Cloud-Modus.

## Installation

Alle Befehle als root.

```bash
# 1. Systembenutzer ohne Login
useradd --system --no-create-home --shell /usr/sbin/nologin x2d

# 2. Dateien
mkdir /opt/x2d-printer
cp x2d-autooff.py config.ini.example /opt/x2d-printer/
cp tools/x2d-test.py /opt/x2d-printer/

# 3. Python-Umgebung
apt install -y python3-venv
python3 -m venv /opt/x2d-printer/venv
/opt/x2d-printer/venv/bin/pip install paho-mqtt requests

# 4. Konfiguration
cd /opt/x2d-printer
cp config.ini.example config.ini
vi config.ini                         # IPs, Seriennummer, Zugangscode, Steckdosen-Passwort
chown -R root:root /opt/x2d-printer
chown root:x2d config.ini && chmod 640 config.ini

# 5. Dienst
cp systemd/x2d-autooff.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now x2d-autooff
journalctl -u x2d-autooff -f
```

### Erster Test (empfohlen)

1. **Lesetest**: `cd /root && /opt/x2d-printer/venv/bin/python /opt/x2d-printer/x2d-test.py` zeigt, was der Drucker meldet, und schreibt `bambu_report.txt` (Seriennummer unkenntlich). Die Zugangsdaten liest es aus der `config.ini` neben dem Script, ohne diese fragt es nach.
2. **Testmodus**: `dry_run = true` lassen, einen Druck machen und im Log nach `TESTMODUS: Würde jetzt Steckdose AUSSCHALTEN` schauen.
3. **Scharf schalten**: `dry_run = false`, dann `systemctl restart x2d-autooff`.

## Konfiguration

Siehe [`config.ini.example`](config.ini.example) – jede Option ist kommentiert. Nach jeder Änderung: `systemctl restart x2d-autooff`.

### Pushover-Prioritäten

Werte: `off` = keine Nachricht für dieses Ereignis (gleichbedeutend mit `-2`), `-1` = still, `0` = normal, `1` = hoch (auch in Ruhezeiten), `2` = Notfall (wiederholt bis bestätigt).

| Schlüssel | Ereignis | Standard |
|---|---|---|
| `prio_finish` | Druck fertig | -1 |
| `prio_off` | Steckdose ausgeschaltet | -1 |
| `prio_delayed` | Abschalten verzögert (Firmware, AMS trocknet …) | -1 |
| `prio_pause_user` | selbst pausiert | -1 |
| `prio_testmode` | Testmodus: würde jetzt ausschalten | -1 |
| `prio_cleanup` | alte Aufnahmen vom USB-Stick gelöscht | -1 |
| `prio_failed` | Druck abgebrochen/fehlgeschlagen | 0 |
| `prio_pause` | Pause wegen eines Problems | 0 |
| `prio_hms` | schwere Druckermeldung (HMS) | 0 |
| `prio_switch_error` | Steckdose nicht schaltbar | 0 |
| `prio_cert` | Drucker-Zertifikat passt nicht zu `tls_fingerprint` | 0 |

`-2` = keine Nachricht, `-1` = still, `0` = normal, `1` = hoch, `2` = Notfall.

## Webinterface (optional)

In der `config.ini` einschalten (`[web] enabled = true`). Es lauscht **nur auf 127.0.0.1**. Für den Zugriff im LAN nginx davorschalten – siehe [`nginx/x2d.conf.example`](nginx/x2d.conf.example) (HTTPS, Passwort, nur LAN). Die einzelnen Befehle (eigenes Zertifikat, Passwort, nginx, UFW) stehen in der [englischen README](README.md#web-interface-optional).

**Diesen Port niemals im Router freigeben.**

## Aufnahmen

Ist die Videoaufnahme eingeschaltet, nimmt der X2D jeden Druck vollständig auf dem USB-Stick auf (Ordner `ipcam`), in Teilen zu etwa 250 MB (rund 10 Minuten). Bambu Studio kann sie beim X2D nicht anzeigen, und der Drucker löscht sie nie – so kommen schnell zig Gigabyte zusammen.

Mit `[recordings] enabled = true` liest der Dienst den Stick per **FTPS** (Port 990, Benutzer `bblp`, gleicher Access Code, Zertifikat wird gegen `tls_fingerprint` geprüft):

- **Webinterface → Aufnahmen**: ein Eintrag pro Druck mit Datum, Dauer, Größe und Vorschaubild; per Klick die einzelnen Teile, jeweils im Browser abspielbar (mit Spulen). „Ganzen Druck abspielen“ zeigt den Druck wie ein Video am Stück: eine Zeitleiste über alle Teile (beliebig spulen), nahtloser Übergang zwischen den Teilen, Tempo 1×–16×, Vollbild. Auf dem Server wird nichts gespeichert – jedes Video kommt direkt vom Drucker. Zeitraffer aus dem Ordner `timelapse` stehen ebenfalls dort.
- **Aufräumen**: Nur die vollen Aufnahmen der letzten `keep_recordings` Drucke bleiben, ältere Teile (samt Vorschaubild) werden gelöscht. Die Aufnahmen werden über die Druckzeiten zugeordnet, die der Dienst selbst gesehen hat (gespeichert in `prints.json`) – so steht bei jedem Eintrag der Modellname; bei älteren Aufnahmen dient die Lücke zwischen den Aufnahmen und das kürzere letzte Teil als Rückfall. Aufgeräumt wird auch während eines Drucks; die neuesten Drucke – auch der, der gerade aufgenommen wird – und alles, was in den letzten 15 Minuten geschrieben wurde, bleiben immer unberührt, und das automatische Abschalten wartet, solange gelöscht wird. Zeitraffer werden nie gelöscht.
- `cleanup_dry_run = true` (Standard) schreibt nur ins Log, was gelöscht würde – prüfen mit `journalctl -u x2d-autooff | grep Aufnahmen`, danach auf `false` stellen.

Hinweis: Der X2D legt Zeitraffer im internen Speicher ab, an den man per FTPS nicht herankommt. Beim Senden aus Bambu Studio (Symbol neben „Zeitraffer“) oder Bambu Handy lässt sich „Extern“ als Ziel wählen; ist der Stick voll, weicht der Drucker ohne Meldung auf den internen Speicher aus. Ob der Browser die Aufnahmen abspielen kann, hängt von ihrem Videoformat ab.

### Backup aufs NAS

Mit `[backup] enabled = true` kopiert der Dienst zusätzlich vom USB-Stick nach `dir` (z. B. ein NAS-Mount):

- `timelapse = true` – Zeitraffer mit Vorschaubild → `Zeitraffer/2026-12-05_13-40_<Modell>.mp4`
- `printfiles = true` – Druckdateien → `Druckdateien/2026-12-05_12-34_<Modell>.gcode.3mf` (lassen sich ohne neues Slicen wieder an den Drucker schicken)
- `videos = false` – volle Aufnahmen → `Videos/<Datum>_<Modell>/…` (rund 1,5 GB pro Stunde Druck; das Aufräumen auf dem Stick wartet dann, bis ein Druck gesichert ist)

Jede Datei wird einmal kopiert, auf dem Ziel wird nie gelöscht. Geschrieben wird nur, wenn `dir` auf einem eingehängten Dateisystem liegt (nicht auf `/`) – fehlt das NAS (z. B. nachts ausgeschaltet), wartet das Backup, statt die eigene Platte vollzuschreiben, und prüft erst nach `retry_hours` (Standard 3) wieder; die Prüfung hat ein Zeitlimit, ein schlafendes NAS blockiert also nichts, und Versäumtes wird nachgeholt, sobald es wieder da ist. Wegen `ProtectSystem=strict` muss das Ziel in der Unit freigegeben werden: `ReadWritePaths=-/pfad/zum/ziel`, danach `systemctl daemon-reload`. Das Webinterface zeigt den Backup-Stand unter „Aufnahmen“.

## Filament-Datenbank

Der Dienst führt eine kleine SQLite-Datenbank (`filament.db` im State-Verzeichnis) über jede Spule, die der Drucker je gesehen hat, und über jeden Druck. Einzustellen ist nichts.

<p align="center"><img src="docs/screenshots/filament-en.png" alt="Filament-Ansicht: eingelegte Spulen, Bestand mit Rest und Ampel, Statistik" width="70%"></p>

- **Bambu-Spulen mit Chip** werden automatisch erfasst: Material, Farbe, Artikelcode, Rollengröße und Rest – und wo die Spule ist: im AMS (mit Fach), im Regal (schon gesehen, gerade nicht eingelegt) oder leer.
- **Spulen ohne Chip** (externe Spule, Fremdfilament): Rollengröße wählen (250 / 500 / 750 / 1000 g, Standard 1000 g) und „Neue Rolle eintragen“; danach wird nach jedem Druck abgezogen. Wird in dem Fach anderes Material oder eine andere Farbe eingelegt, kommt die alte Rolle automatisch ins Regal.
- **Verbrauch pro Druck** kommt aus der Druckdatei selbst (`Metadata/slice_info.config` in der `.gcode.3mf`): Gramm **und Meter**, die Bambu Studio für genau das berechnet hat, was geslict und geschickt wurde – eine Teilplatte zählt nur, was gedruckt wurde. Die Datei wird schon beim Druckstart gelesen, damit eine spätere Datei mit gleichem Namen nichts durcheinanderbringt. Abgebrochene Drucke zählen anteilig nach Fortschritt. Ohne Druckdatei dient der Rückgang der AMS-Anzeige (nur Chip-Spulen), die Länge wird dann aus dem Gewicht berechnet (1,75 mm, Dichte des Materials).
- Bei Chip-Spulen rechnet das Script ab dem Stand bei Druckbeginn; meldet das AMS deutlich weniger, gilt das AMS – nichts wird doppelt abgezogen.
- **Dashboard**: kompakte Karte mit der Ampel der Rolle mit dem wenigsten Rest, Anzahl Rollen und Gesamtgewicht, Rollen unter 50 % und Drucke / Druckzeit / Gramm / Meter für diesen Monat, dieses Jahr und gesamt. „Öffnen ↗“ öffnet die volle Ansicht in einem eigenen Tab (`/filament`).
- **Filament-Tab**: eine Zeile pro Rolle – Farbe, Name, Ort und zuletzt gesehen, darunter die Einstellungen (Rollengröße, „Rest ändern“, „leer“); rechts Rest in Gramm und % sowie die **Ampel** (grün > 50 %, gelb > 25 %, rot darunter). Suche (Material, Farbe, Fach) und Sortierung (Ort, wenig/viel Rest, Name). „leer“ nimmt eine Rolle aus dem Bestand, ohne sie zu löschen – sie steht dann unter „Leere Rollen“ und lässt sich zurückholen. Vorrat nach Material und Farbe. **Statistik** gesamt, pro Jahr oder pro Monat: Drucke, Druckzeit, Verbrauch in kg und m/km, Verbrauch pro Monat (bzw. pro Tag), nach Material, nach Farbe, letzte Drucke.
- Mit `[backup]` wird einmal am Tag eine saubere Kopie der Datenbank nach `Datenbank/filament.db` gesichert.

## Fehlertexte

Der Drucker schickt nur Fehlercodes (z. B. `0C00_8005`). Die passenden Texte stammen aus den Tabellen, die Bambu Studio mitbringt. Diese stehen unter der AGPL-3.0 und sind deshalb **nicht Teil dieses Projekts**: Das Script lädt sie selbst aus dem GitHub-Repository von Bambu Lab (`raw.githubusercontent.com/bambulab/BambuStudio/…/resources/hms/`), speichert sie in `/var/lib/x2d-autooff/` zwischen und aktualisiert sie wöchentlich. Welche Tabelle passt, ergibt sich aus den ersten drei Zeichen der Seriennummer (X2D: `20P`). Klappt der Download nicht, werden nur die Codes angezeigt.

## Sicherheitshinweise

- Läuft als eigener Systembenutzer ohne Rechte mit systemd-Absicherung; der Drucker wird nur gelesen. Verbindungen ins Internet: Pushover (falls aktiviert) und der wöchentliche Download der Fehlertext-Tabellen von Bambu über GitHub.
- Das Webinterface lauscht nur auf 127.0.0.1; ins LAN bringt es nginx mit HTTPS, Passwort und Beschränkung aufs Heimnetz. Alle Druckerdaten werden als Text angezeigt (kein Einschleusen von HTML).
- Passwörter erscheinen nie im Log, in Pushover-Nachrichten oder auf der Webseite.
- **Drucker-Zertifikat festlegen (empfohlen):** Bambu-Drucker nutzen ein selbstsigniertes Zertifikat, das sich nicht auf dem üblichen Weg prüfen lässt. Beim ersten Start steht der SHA-256-Fingerabdruck im Log – als `tls_fingerprint` in die `config.ini` eintragen. Danach wird nur noch genau dieser Drucker akzeptiert, ein vorgetäuschtes Gerät im LAN kann das Script nicht zum Abschalten bringen.
- **Tasmota nutzt unverschlüsseltes HTTP.** Wer im LAN mitlesen kann, sieht das Steckdosen-Passwort und könnte die Steckdose direkt schalten. Die Steckdose gehört daher in ein vertrauenswürdiges Netz (oder ein eigenes IoT-VLAN).

## Hinweise

- **AMS-Trocknung**: Das AMS 2 Pro kann nicht eigenständig trocknen – wird der Drucker ausgeschaltet, endet die Trocknung. Das Script schaltet nicht ab, solange das AMS eine Trocknung meldet (`dry_time > 0`). Am echten X2D geprüft (Trocknung während eines Drucks): Das Abschalten bleibt mit „AMS trocknet“ gesperrt, und das Webinterface zeigt die Trocknung oben im AMS-Bereich (Filament, Temperatur, Restzeit).
- **Log**: `journalctl -u x2d-autooff` (Zeitstempel in Serverzeit).
- **Zustandsdatei**: `/var/lib/x2d-autooff/state.json` (zwei Schreibvorgänge pro Druck).

## Danke

- Bedeutung der Druckerstufen (`stg_cur`) aus dem Community-Projekt [ha-bambulab](https://github.com/greghesp/ha-bambulab).
- Bambu Lab ist eine Marke des jeweiligen Inhabers. Dieses Projekt steht in keiner Verbindung zu Bambu Lab.

## Lizenz

Copyright (C) 2026 Florian Lamml

Freie Software unter der **GNU General Public License Version 2** oder (nach Wahl) jeder späteren Version, siehe [LICENSE](LICENSE). Kurz gesagt: Jeder darf das Programm nutzen, verändern und weitergeben – auch kommerziell –, muss dabei aber den Copyright-Hinweis erhalten und veränderte Versionen ebenfalls unter der GPL mit Quellcode weitergeben. **Ohne jede Gewährleistung.**
