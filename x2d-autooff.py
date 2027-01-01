#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 Florian Lamml
#
# This program is free software; you can redistribute it and/or modify it under
# the terms of the GNU General Public License as published by the Free Software
# Foundation; either version 2 of the License, or (at your option) any later version.
# This program is distributed WITHOUT ANY WARRANTY. See the LICENSE file for details.
"""
Bambu Lab X2D überwachen und nach Druckende eine Tasmota-WLAN-Steckdose
(z. B. Delock 11826) ausschalten.

Grundsatz: IM ZWEIFEL NICHT ABSCHALTEN.
Geschaltet wird nur, wenn ALLE Prüfungen eindeutig "Ruhe" melden:
  - Ein Druck wurde beobachtet und der Drucker meldet FINISH
  - Keine Firmware-Aktualisierung (upgrade_state in der Whitelist)
  - Kein Dateiupload zum Drucker (upload.status = idle)
  - Keine Sonderaktion (Kalibrierung o.ä.; stg_cur = Leerlauf)
  - Kein AMS-Trocknungsvorgang
  - Keine Heizung aktiv (Solltemperatur aller Düsen und des Betts = 0)
  - Alle Düsen unter cooldown_temp
  - Dieser Ruhezustand besteht ununterbrochen seit delay_min Minuten
  - Unmittelbar vor dem Schalten wird ein frischer Gesamtstatus angefordert
    und alles noch einmal geprüft
Fehlt ein Wert oder hat er einen unbekannten Inhalt, wird NICHT geschaltet.

Im Testmodus (dry_run = true) wird nur geloggt, NICHT geschaltet.

Konfiguration: config.ini im selben Ordner (siehe config.ini.example).
Start:         ./venv/bin/python x2d-autooff.py
"""

import configparser
import hashlib
import json
import os
import re
import ssl
import sys
import threading
import time
from pathlib import Path

import paho.mqtt.client as mqtt
import requests

BASE_DIR = Path(__file__).resolve().parent
CONFIG_FILE = BASE_DIR / "config.ini"

IDLE_STAGES = {0, 255, -1}          # stg_cur-Werte, die "keine Sonderaktion" bedeuten

# Bedeutung von stg_cur – aus der Community (ha-bambulab) übernommen; unbekannte Nummern als Zahl
STAGES = {
    1: "Bett nivellieren",
    2: "Bett aufheizen",
    3: "Vibrationskompensation",
    4: "Filament wechseln",
    5: "Pause (M400)",
    6: "Pause: Filament leer",
    7: "Düse aufheizen",
    8: "Extrusion kalibrieren",
    9: "Bettoberfläche scannen",
    10: "Erste Schicht prüfen",
    11: "Druckplatte erkennen",
    12: "Lidar kalibrieren",
    13: "Achsen referenzieren",
    14: "Düse reinigen",
    15: "Extrudertemperatur prüfen",
    16: "Pause durch Benutzer",
    17: "Pause: Abdeckung",
    19: "Fluss kalibrieren",
    20: "Pause: Düsentemperatur",
    21: "Pause: Betttemperatur",
    22: "Filament entladen",
    23: "Pause: Schrittverlust",
    24: "Filament laden",
    25: "Motorgeräusch kalibrieren",
    26: "Pause: AMS getrennt",
    27: "Pause: Lüfter Hotend",
    28: "Pause: Kammertemperatur",
    29: "Kammer abkühlen",
    30: "Pause durch G-Code",
    32: "Pause: Filament an Düse",
    33: "Pause: Schneider",
    34: "Pause: Fehler erste Schicht",
    35: "Pause: Düse verstopft",
}

STAGES_EN = {
    1: "Auto bed leveling",
    2: "Heatbed preheating",
    3: "Vibration compensation",
    4: "Changing filament",
    5: "M400 pause",
    6: "Paused: filament runout",
    7: "Heating hotend",
    8: "Calibrating extrusion",
    9: "Scanning bed surface",
    10: "Inspecting first layer",
    11: "Identifying build plate",
    12: "Calibrating micro lidar",
    13: "Homing toolhead",
    14: "Cleaning nozzle tip",
    15: "Checking extruder temperature",
    16: "Paused by user",
    17: "Paused: front cover",
    19: "Calibrating extrusion flow",
    20: "Paused: nozzle temperature malfunction",
    21: "Paused: heatbed temperature malfunction",
    22: "Unloading filament",
    23: "Paused: skipped step",
    24: "Loading filament",
    25: "Calibrating motor noise",
    26: "Paused: AMS lost",
    27: "Paused: heatbreak fan speed low",
    28: "Paused: chamber temperature control error",
    29: "Cooling chamber",
    30: "Paused by G-code",
    32: "Paused: filament on nozzle",
    33: "Paused: cutter error",
    34: "Paused: first layer error",
    35: "Paused: nozzle clog",
}


def stage_name(stg, lang="de"):
    table = STAGES_EN if lang == "en" else STAGES
    if stg is None:
        return None
    return table.get(stg) or (("Stage " if lang == "en" else "Stufe ") + str(stg))


# Texte für Webinterface und Pushover (das Log bleibt deutsch)
MSG = {
    # Gründe, warum nicht abgeschaltet wird
    "fw_unknown":     {"de": "Firmware-Status unbekannt", "en": "firmware status unknown"},
    "fw_busy":        {"de": "Firmware-Aktualisierung aktiv/unklar ({st})", "en": "firmware update active/unclear ({st})"},
    "upload_unknown": {"de": "Upload-Status unbekannt", "en": "upload status unknown"},
    "upload_busy":    {"de": "Dateiupload läuft ({st})", "en": "file upload in progress ({st})"},
    "stage_unknown":  {"de": "Druckerstufe unbekannt", "en": "printer stage unknown"},
    "stage_busy":     {"de": "Sonderaktion läuft ({stage})", "en": "special action running ({stage})"},
    "ams_drying":     {"de": "AMS trocknet", "en": "AMS is drying"},
    "nozzle_heat":    {"de": "Düsenheizung aktiv (Soll {t} °C)", "en": "nozzle heater active (target {t} °C)"},
    "nozzle_heat_lr": {"de": "Düsenheizung aktiv (Soll links {l} °C, rechts {r} °C)", "en": "nozzle heater active (target left {l} °C, right {r} °C)"},
    "bed_unknown":    {"de": "Bett-Solltemperatur unbekannt", "en": "bed target temperature unknown"},
    "bed_heat":       {"de": "Bettheizung aktiv (Soll {t} °C)", "en": "bed heater active (target {t} °C)"},
    "nozzle_unknown": {"de": "Düsentemperatur unbekannt", "en": "nozzle temperature unknown"},
    "nozzles_warm":   {"de": "Düsen noch warm (links {l} °C, rechts {r} °C)", "en": "nozzles still warm (left {l} °C, right {r} °C)"},
    "nozzle_warm":    {"de": "Düse noch warm ({t} °C)", "en": "nozzle still warm ({t} °C)"},
    "printer_active": {"de": "Drucker ist aktiv ({st})", "en": "printer is active ({st})"},
    "plug_not_on":    {"de": "Steckdose ist nicht an", "en": "plug is not on"},
    "printer_unreach":{"de": "Drucker nicht erreichbar", "en": "printer not reachable"},
    "status":         {"de": "Status {st}", "en": "status {st}"},
    # Automatik
    "auto_pending":   {"de": "Prüfe gemerkte Überwachung von '{job}' …", "en": "checking remembered watch of '{job}' …"},
    "auto_none":      {"de": "Kein Druck überwacht – schaltet nicht automatisch ab.", "en": "No print watched – will not switch off automatically."},
    "auto_quiet":     {"de": "Alles ruhig – schaltet in ca. {min} min ab.", "en": "All quiet – switching off in about {min} min."},
    "auto_waiting":   {"de": "Wartet: {reasons}", "en": "Waiting: {reasons}"},
    "auto_watching":  {"de": "Druck '{job}' wird überwacht.", "en": "Watching print '{job}'."},
    "auto_keep":      {"de": " Bleibt nach diesem Druck einmalig an.", "en": " Stays on once after this print."},
    # Schalten über das Webinterface
    "sw_on_ok":       {"de": "Steckdose eingeschaltet. Der Drucker startet, das dauert etwa 1–2 Minuten.",
                       "en": "Plug switched on. The printer is starting, this takes about 1–2 minutes."},
    "sw_plug_err":    {"de": "Steckdose nicht erreichbar: {e}", "en": "Plug not reachable: {e}"},
    "sw_already_off": {"de": "Steckdose ist bereits aus.", "en": "Plug is already off."},
    "sw_unreach":     {"de": "Drucker nicht erreichbar (startet evtl. gerade). Sicherheitshalber wird nicht ausgeschaltet.",
                       "en": "Printer not reachable (maybe still starting). Not switching off to be safe."},
    "sw_no_fresh":    {"de": "Keine frische Antwort vom Drucker – nicht ausgeschaltet.", "en": "No fresh answer from the printer – not switched off."},
    "sw_refused":     {"de": "Nicht ausgeschaltet: {reasons}", "en": "Not switched off: {reasons}"},
    "sw_dry":         {"de": "Testmodus: Alle Prüfungen bestanden, es wurde aber nicht geschaltet.",
                       "en": "Dry run: all checks passed, but nothing was switched."},
    "sw_error":       {"de": "Fehler beim Schalten: {e}", "en": "Error while switching: {e}"},
    "sw_rec_busy":    {"de": "Nicht ausgeschaltet – auf dem USB-Stick wird gerade aufgeräumt. Gleich nochmal versuchen.",
                       "en": "Not switched off – recordings on the USB stick are being cleaned up. Try again in a moment."},
    "rec_busy":       {"de": "Aufnahmen werden gerade aufgeräumt", "en": "recordings are being cleaned up"},
    "sw_off_ok":      {"de": "Drucker ausgeschaltet.", "en": "Printer switched off."},
    "keep_set":       {"de": "Steckdose bleibt nach diesem Druck einmalig an.",
                       "en": "The plug stays on once after this print."},
    "keep_unset":     {"de": "Automatisches Ausschalten wieder aktiv.", "en": "Automatic switch-off active again."},
    "remain_reset":   {"de": "Restwert für AMS {ams} Fach {slot} zurückgesetzt – es gilt wieder der Wert des Druckers.",
                       "en": "Remaining value for AMS {ams} slot {slot} reset – the printer's value applies again."},
    "remain_nores":   {"de": "Für dieses Fach ist nichts gespeichert (keine Bambu-Spule erkannt).",
                       "en": "Nothing stored for this slot (no Bambu spool detected)."},
    "fil_new":        {"de": "Neue Rolle eingetragen.", "en": "New roll registered."},
    "fil_empty":      {"de": "Spule als leer ausgetragen.", "en": "Spool marked as empty."},
    "fil_restore":    {"de": "Spule zurück im Bestand.", "en": "Spool back in stock."},
    "fil_size":       {"de": "Rollengröße geändert.", "en": "Roll size changed."},
    "fil_remain":     {"de": "Restmenge geändert.", "en": "Remaining amount changed."},
    "fil_bad":        {"de": "Das ging nicht (Fach leer, Chip-Spule oder ungültige Menge).",
                       "en": "That didn't work (empty slot, chip spool or invalid amount)."},
    "keep_nojob":     {"de": "Kein Druck überwacht – es gibt nichts auszusetzen.",
                       "en": "No print watched – nothing to skip."},
    # Pushover
    "po_finish_t":    {"de": "X2D: Druck fertig", "en": "X2D: print finished"},
    "po_finish":      {"de": "'{job}' ist fertig. Die Steckdose schaltet nach dem Abkühlen und {min} min Ruhe ab.",
                       "en": "'{job}' is finished. The plug switches off after cooling down and {min} min of quiet."},
    "po_finish_keep": {"de": "'{job}' ist fertig. Die Steckdose bleibt wie gewünscht an (Ausschalten einmalig ausgesetzt).",
                       "en": "'{job}' is finished. The plug stays on as requested (switch-off skipped once)."},
    "po_failed_keep": {"de": " Die Steckdose bleibt wie gewünscht an (Ausschalten einmalig ausgesetzt).",
                       "en": " The plug stays on as requested (switch-off skipped once)."},
    "po_failed_t":    {"de": "X2D: Druck abgebrochen/fehlgeschlagen", "en": "X2D: print cancelled/failed"},
    "po_failed":      {"de": "'{job}' wurde abgebrochen oder ist fehlgeschlagen.", "en": "'{job}' was cancelled or failed."},
    "po_failed_on":   {"de": " Die Steckdose bleibt an.", "en": " The plug stays on."},
    "po_failed_off":  {"de": " Die Steckdose schaltet nach dem Abkühlen ab.", "en": " The plug switches off after cooling down."},
    "po_pause_t":     {"de": "X2D: Druck pausiert", "en": "X2D: print paused"},
    "po_pause":       {"de": "'{job}' pausiert: {why}.", "en": "'{job}' paused: {why}."},
    "po_unknown":     {"de": "unbekannter Grund", "en": "unknown reason"},
    "po_link":        {"de": "Erklärung bei Bambu Lab", "en": "Explanation at Bambu Lab"},
    "po_reason":      {"de": "Grund: {why}.", "en": "Reason: {why}."},
    "po_hms_txt":     {"de": "'{job}': {text} (HMS_{code})", "en": "'{job}': {text} (HMS_{code})"},
    "po_hms_t":       {"de": "X2D: Fehlermeldung", "en": "X2D: printer error"},
    "po_hms":         {"de": "'{job}': Drucker meldet HMS_{code}. Details unter dem Link.",
                       "en": "'{job}': printer reports HMS_{code}. Details via the link."},
    "po_delayed_t":   {"de": "X2D: Abschalten verzögert", "en": "X2D: switch-off delayed"},
    "po_delayed":     {"de": "Druck '{job}' fertig, aber: {reasons}. Steckdose bleibt an, bis wieder alles ruhig ist.",
                       "en": "Print '{job}' finished, but: {reasons}. The plug stays on until everything is quiet again."},
    "po_test_t":      {"de": "X2D: Testmodus", "en": "X2D: dry run"},
    "po_test":        {"de": "Druck '{job}' fertig – Steckdose WÜRDE jetzt ausschalten (Düsen {noz} °C).",
                       "en": "Print '{job}' finished – the plug WOULD switch off now (nozzles {noz} °C)."},
    "po_off_t":       {"de": "X2D ausgeschaltet", "en": "X2D switched off"},
    "po_off":         {"de": "Druck '{job}' fertig. Drucker abgekühlt (Düsen {noz} °C), Steckdose ist jetzt {res}.",
                       "en": "Print '{job}' finished. Printer cooled down (nozzles {noz} °C), plug is now {res}."},
    "po_swerr_t":     {"de": "X2D: Abschalten fehlgeschlagen", "en": "X2D: switch-off failed"},
    "po_swerr":       {"de": "Steckdose konnte nicht geschaltet werden: {e}", "en": "The plug could not be switched: {e}"},
    "po_rec_t":       {"de": "X2D: Aufnahmen aufgeräumt", "en": "X2D: recordings cleaned up"},
    "po_rec":         {"de": "{n} alte Aufnahme-Stücke gelöscht, {gb} GB frei. Behalten: die letzten {keep} Drucke.",
                       "en": "{n} old recording parts deleted, {gb} GB freed. Kept: the last {keep} prints."},
    "po_cert_t":      {"de": "X2D: Drucker-Zertifikat passt nicht", "en": "X2D: printer certificate mismatch"},
    "po_cert":        {"de": "Das Zertifikat des Druckers ({ip}) passt nicht zum hinterlegten Fingerabdruck. "
                             "Die Automatik ist aus, die Steckdose wird NICHT geschaltet. Nach einem Firmware-Update: "
                             "tls_fingerprint in der config.ini leeren, Dienst neu starten und den neuen Wert aus dem Log eintragen.",
                       "en": "The printer's certificate ({ip}) does not match the stored fingerprint. Automation is off, "
                             "the plug will NOT be switched. After a firmware update: clear tls_fingerprint in config.ini, "
                             "restart the service and enter the new value from the log."},
}


def tr(key, lang="de", **kw):
    m = MSG.get(key, {})
    text = m.get(lang) or m.get("de") or key
    return text.format(**kw)


def fmt_reason(r, lang="de"):
    """Ein Grund ist (Schlüssel, Parameter); Stufen werden sprachabhängig benannt."""
    key, kw = r
    kw = dict(kw)
    if "stg" in kw:
        kw["stage"] = stage_name(kw.pop("stg"), lang)
    return tr(key, lang, **kw)


def fmt_reasons(rs, lang="de"):
    return "; ".join(fmt_reason(r, lang) for r in rs)



def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


def deep_merge(dst, src):
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            deep_merge(dst[k], v)
        else:
            dst[k] = v


def split_temp(value):
    """X2D packt Temperaturen: untere 16 Bit = Ist, obere 16 Bit = Soll.
    Rückgabe (ist, soll); soll ist None, wenn nicht gepackt."""
    if isinstance(value, int) and value > 0xFFFF:
        return value & 0xFFFF, value >> 16
    return value, None


def fan_pct(value):
    """Bambu meldet Lüfter in Stufen 0–15 -> Prozent (auf 10 gerundet)."""
    v = to_int(value)
    return None if v is None else int(round(v / 15 * 10) * 10)


def to_float(value, default=None):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def to_int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------
# Steckdose (Tasmota)
# --------------------------------------------------------------------------
class TasmotaPlug:
    def __init__(self, ip, user, password, timeout=5):
        self.host = ip
        self.url = f"http://{ip}/cm"
        self.auth = {"user": user, "password": password} if password else {}
        self.timeout = timeout

    def _cmd(self, command):
        # Fehlermeldungen von requests enthalten die komplette URL samt Passwort –
        # deshalb nie weiterreichen, sondern durch eine eigene Meldung ersetzen.
        try:
            r = requests.get(self.url, params={**self.auth, "cmnd": command},
                             timeout=self.timeout)
            r.raise_for_status()
            data = r.json()
        except requests.exceptions.HTTPError as e:
            raise RuntimeError(f"HTTP {e.response.status_code} von {self.host}") from None
        except requests.exceptions.Timeout:
            raise RuntimeError(f"Zeitüberschreitung bei {self.host}") from None
        except requests.exceptions.RequestException as e:
            raise RuntimeError(f"keine Verbindung zu {self.host} ({type(e).__name__})") from None
        except ValueError:
            raise RuntimeError(f"ungültige Antwort von {self.host}") from None
        if "WARNING" in data:
            raise RuntimeError(f"Tasmota: {data['WARNING']} (Passwort prüfen)")
        return data

    def state(self):
        return self._cmd("Power").get("POWER")

    def on(self):
        return self._cmd("Power On").get("POWER")

    def off(self):
        return self._cmd("Power Off").get("POWER")


# --------------------------------------------------------------------------
# Pushover-Benachrichtigung (optional)
# --------------------------------------------------------------------------
# Standard-Prioritäten je Ereignis (überschreibbar in config.ini, Abschnitt [pushover])
#  -2 = gar keine Benachrichtigung, -1 = still, 0 = normal, 1 = hoch (ignoriert Ruhezeiten),
#   2 = Notfall (wiederholt sich, bis bestätigt)
DEFAULT_PRIOS = {
    "prio_finish": -1,        # Druck fertig
    "prio_off": -1,           # Steckdose ausgeschaltet
    "prio_delayed": -1,       # Abschalten verzögert (Firmware, AMS trocknet ...)
    "prio_pause_user": -1,    # selbst pausiert
    "prio_testmode": -1,      # Testmodus: würde jetzt ausschalten
    "prio_cleanup": -1,       # alte Aufnahmen auf dem USB-Stick gelöscht
    "prio_failed": 0,         # Druck abgebrochen/fehlgeschlagen
    "prio_pause": 0,          # Pause wegen eines Problems
    "prio_hms": 0,            # schwere Fehlermeldung des Druckers
    "prio_switch_error": 0,   # Steckdose konnte nicht geschaltet werden
    "prio_cert": 0,           # Drucker-Zertifikat passt nicht (z. B. nach Firmware-Update)
}


class Pushover:
    URL = "https://api.pushover.net/1/messages.json"

    def __init__(self, token, user, prios=None):
        self.token = token
        self.user = user
        self.prios = {**DEFAULT_PRIOS, **(prios or {})}

    def send(self, title, message, event, url=None, url_title=None):
        prio = self.prios.get(event, 0)
        if prio <= -2:
            return                      # für dieses Ereignis abgeschaltet
        data = {"token": self.token, "user": self.user,
                "title": title, "message": message, "priority": prio}
        if url:                         # anklickbarer Link unter der Nachricht
            data.update({"url": url, "url_title": url_title or url})
        if prio == 2:                   # Notfall: Pushover verlangt Wiederholung + Ablauf
            data.update({"retry": 60, "expire": 3600})
        try:
            r = requests.post(self.URL, timeout=30, data=data)
            if r.status_code != 200:
                log(f"[Pushover] Fehler {r.status_code}: {r.text}")
            else:
                log(f"[Pushover] Nachricht gesendet ({event}, Prio {prio}).")
        except Exception as e:
            log(f"[Pushover] nicht erreichbar: {e}")


class NoNotify:
    def send(self, *args, **kwargs):
        pass


# --------------------------------------------------------------------------
# Klartexte zu Fehlercodes (HMS / print_error)
# Quelle: die Tabellen, die Bambu Studio mitbringt. Sie stehen unter der AGPL-3.0
# und werden deshalb NICHT mit diesem Projekt verteilt, sondern vom eigenen Server
# direkt bei Bambu Lab (GitHub) geladen und lokal zwischengespeichert.
# --------------------------------------------------------------------------
class ErrorCatalog:
    URL = ("https://raw.githubusercontent.com/bambulab/BambuStudio/master/"
           "resources/hms/hms_{lang}_{model}.json")
    MAX_AGE = 7 * 24 * 3600

    def __init__(self, directory, serial, langs=("de", "en")):
        model = (serial or "")[:3].upper()
        # Modellkennung = erste 3 Zeichen der Seriennummer (X2D: "20P")
        self.model = model if len(model) == 3 and model.isalnum() else None
        self.dir = Path(directory) if directory else None
        self.langs = langs
        self.tables = {}
        self.lock = threading.Lock()
        if not self.model:
            log("[Fehlertexte] Seriennummer unbekannt – nur Fehlercodes ohne Text.")
            return
        for lang in langs:
            self._load_file(lang)
        threading.Thread(target=self._refresh_loop, daemon=True).start()

    def _path(self, lang):
        return self.dir / f"hms_{lang}_{self.model}.json" if self.dir else None

    @staticmethod
    def _parse(raw):
        data = json.loads(raw)["data"]
        table = {}
        for sec in ("device_hms", "device_error"):
            entries = data.get(sec, {})
            for key, val in entries.items():
                if isinstance(val, list):
                    for it in val:
                        code = str(it.get("ecode", "")).upper()
                        text = str(it.get("intro", "")).strip()
                        if code and text:
                            table[code] = text
        return table

    def _load_file(self, lang):
        path = self._path(lang)
        if path and path.exists():
            try:
                table = self._parse(path.read_text(encoding="utf-8"))
                with self.lock:
                    self.tables[lang] = table
                return path.stat().st_mtime
            except Exception as e:
                log(f"[Fehlertexte] Zwischenspeicher {lang} unlesbar ({type(e).__name__}).")
        return 0

    def _fetch(self, lang):
        r = requests.get(self.URL.format(lang=lang, model=self.model), timeout=30)
        r.raise_for_status()
        table = self._parse(r.text)            # erst prüfen, dann speichern
        with self.lock:
            self.tables[lang] = table
        path = self._path(lang)
        if path:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(r.text, encoding="utf-8")
            os.replace(tmp, path)
        log(f"[Fehlertexte] {len(table)} Einträge ({lang}, Modell {self.model}) geladen.")

    def _refresh_loop(self):
        while True:
            for lang in self.langs:
                path = self._path(lang)
                age = time.time() - (path.stat().st_mtime if path and path.exists() else 0)
                if lang not in self.tables or age > self.MAX_AGE:
                    try:
                        self._fetch(lang)
                    except Exception as e:
                        log(f"[Fehlertexte] Laden ({lang}) fehlgeschlagen: {type(e).__name__} – "
                            "es werden nur Codes angezeigt.")
            time.sleep(6 * 3600)

    def text(self, code, lang="de"):
        key = str(code).replace("_", "").replace("-", "").upper()
        with self.lock:
            return (self.tables.get(lang, {}).get(key)
                    or self.tables.get("en", {}).get(key))


class NoCatalog:
    def text(self, code, lang="de"):
        return None


def error_url(code, lang="de"):
    """Link zur Erklärung bei Bambu Lab – derselbe, den Bambu Studio öffnet.
    Bewusst OHNE Seriennummer (Bambu Studio hängt sie an, wir nicht)."""
    c = re.sub(r"[^0-9A-Fa-f]", "", str(code)).upper()
    if len(c) == 16:      # HMS-Meldung
        return f"https://e.bambulab.com/index.php?e={c}&s=device_hms&lang={'de' if lang == 'de' else 'en'}"
    # Druckfehler (8 Stellen): Tabelle im Bambu-Wiki
    return f"https://wiki.bambulab.com/{'de' if lang == 'de' else 'en'}/hms/error-code"


def printer_errors(s, catalog, lang="de"):
    """Alle aktuellen Meldungen des Druckers: [{code, level, text, url}]."""
    out = []
    pe = s.get("print_error") or 0
    if pe:
        c = f"{pe & 0xFFFFFFFF:08X}"
        code = f"{c[:4]}_{c[4:]}"
        out.append({"code": code, "level": 1, "text": catalog.text(c, lang), "url": error_url(code, lang)})
    for h in s.get("hms", []) or []:
        out.append({"code": h["code"], "level": h["level"], "text": catalog.text(h["code"], lang),
                    "url": error_url(h["code"], lang)})
    return out


def describe_errors(errs, lang="de"):
    """Kurzer Text für Pushover/Log: 'Klartext (Code)' bzw. nur Code."""
    return "; ".join(f"{e['text']} ({e['code']})" if e["text"] else e["code"] for e in errs)


# --------------------------------------------------------------------------
# Drucker (MQTT, nur lesen)
# --------------------------------------------------------------------------
class Printer:
    def __init__(self, ip, serial, access_code, fingerprint=None):
        self.ip = ip
        # Optional: SHA-256 des Drucker-Zertifikats. Ist es gesetzt, werden nur Daten
        # von genau diesem Gerät akzeptiert (Schutz gegen ein vorgetäuschtes Gerät im LAN).
        self.fingerprint = (fingerprint or "").replace(":", "").strip().lower() or None
        self.trusted = False
        self._fp_logged = False
        self.on_cert_mismatch = None          # Rückruf für Benachrichtigung (einmalig)
        self._mismatch_notified = False
        self.serial = serial
        self.state = {}
        self.lock = threading.Lock()
        self.connected = False
        self.last_msg = 0.0

        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                                  client_id=f"x2d-autooff-{int(time.time())}")
        self.client.username_pw_set("bblp", access_code)
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE      # selbstsigniertes Zertifikat
        self.client.tls_set_context(ctx)
        # Kurzer Höchstabstand: Nach dem Einschalten soll der Drucker schnell
        # wieder erkannt werden (ein Versuch im LAN kostet praktisch nichts).
        self.client.reconnect_delay_set(min_delay=2, max_delay=15)
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message

    def _on_connect(self, client, userdata, flags, rc, props):
        if rc.is_failure:
            log(f"[Drucker] Verbindung abgelehnt: {rc}")
            return
        try:
            der = client.socket().getpeercert(binary_form=True)
            fp = hashlib.sha256(der).hexdigest()
        except Exception as e:
            fp = None
            log(f"[Drucker] Zertifikat nicht lesbar: {type(e).__name__}")
        if self.fingerprint:
            if fp != self.fingerprint:
                log("[Drucker] WARNUNG: Zertifikat passt NICHT zum hinterlegten Fingerabdruck – "
                    "Verbindung wird ignoriert.")
                self.trusted = False
                if self.on_cert_mismatch and not self._mismatch_notified:
                    self._mismatch_notified = True
                    # nicht im MQTT-Thread warten – Pushover kann bis zu 30 s brauchen
                    threading.Thread(target=self.on_cert_mismatch, daemon=True).start()
                client.disconnect()
                return
        elif fp and not self._fp_logged:
            self._fp_logged = True
            log(f"[Drucker] Zertifikat-Fingerabdruck (SHA-256): {fp} – "
                "optional als tls_fingerprint in config.ini eintragen.")
        self.trusted = True
        log(f"[Drucker] Verbunden mit {self.ip}")
        self.connected = True
        client.subscribe(f"device/{self.serial}/report")
        self.push_all()

    def _on_disconnect(self, client, userdata, flags, rc, props):
        if self.connected:
            log(f"[Drucker] Verbindung getrennt ({rc}) – Drucker aus? Versuche erneut ...")
        self.connected = False
        self.trusted = False

    def _on_message(self, client, userdata, msg):
        if not self.trusted:
            return
        try:
            data = json.loads(msg.payload)
        except ValueError:
            return
        with self.lock:
            deep_merge(self.state, data)
            self.last_msg = time.time()

    def push_all(self):
        self.client.publish(f"device/{self.serial}/request", json.dumps(
            {"pushing": {"sequence_id": "1", "command": "pushall"}}))

    def start(self):
        self.client.connect_async(self.ip, 8883, keepalive=60)
        self.client.loop_start()

    def snapshot(self):
        """Liefert alle für die Entscheidung relevanten Werte."""
        with self.lock:
            p = self.state.get("print", {})
            dev = p.get("device", {}) if isinstance(p.get("device"), dict) else {}

            nozzles, nozzle_targets, per_nozzle_targets = [], [], []
            for e in dev.get("extruder", {}).get("info", []) or []:
                ist, soll = split_temp(e.get("temp"))
                if isinstance(ist, (int, float)):
                    nozzles.append(ist)
                per_nozzle_targets.append(soll if soll is not None else 0)
                if soll is not None:
                    nozzle_targets.append(soll)
            if not nozzles and isinstance(p.get("nozzle_temper"), (int, float)):
                nozzles = [p["nozzle_temper"]]
            # Gesamtwert zusätzlich prüfen (Sicherheit), aber nicht doppelt anzeigen
            top_target = p.get("nozzle_target_temper") if isinstance(p.get("nozzle_target_temper"), (int, float)) else None
            if top_target is not None:
                nozzle_targets.append(top_target)

            dry_times, drying = [], None
            for unit in (p.get("ams", {}) or {}).get("ams", []) or []:
                dt_ = to_int(unit.get("dry_time"), 0)
                dry_times.append(dt_)
                if dt_ > 0 and drying is None:
                    ds = unit.get("dry_setting") if isinstance(unit.get("dry_setting"), dict) else {}
                    drying = {"min": dt_,
                              "temp": to_int(ds.get("dry_temperature", unit.get("dry_temperature")), 0) or None,
                              "filament": str(ds.get("dry_filament") or unit.get("dry_filament") or "")[:20]}

            trays = []
            for unit in (p.get("ams", {}) or {}).get("ams", []) or []:
                for t in unit.get("tray", []) or []:
                    trays.append({
                        "ams": to_int(unit.get("id"), 0),
                        "slot": to_int(t.get("id"), 0),
                        "type": t.get("tray_type") or "",
                        "name": t.get("tray_sub_brands") or "",
                        "color": (t.get("tray_color") or "")[:6],
                        "remain": t.get("remain"),
                        "uuid": t.get("tray_uuid") or "",
                        "idx": t.get("tray_info_idx") or "",
                        "weight": t.get("tray_weight"),
                        "code": t.get("tray_id_name") or "",
                    })
            ext = []
            for v in p.get("vir_slot", []) or []:
                ext.append({
                    "slot": to_int(v.get("id")),
                    "type": v.get("tray_type") or "",
                    # nur was der Drucker selbst meldet (externe Spule hat keinen Chip-Leser)
                    "name": v.get("tray_sub_brands") or "",
                    "color": (v.get("tray_color") or "")[:6],
                })
            ams_temp = ams_hum = None
            units = (p.get("ams", {}) or {}).get("ams", []) or []
            if units:
                ams_temp = units[0].get("temp")
                ams_hum = units[0].get("humidity_raw")
            chamber = dev.get("ctc", {}).get("info", {}).get("temp")

            light = None
            for l in p.get("lights_report", []) or []:
                if l.get("node") == "chamber_light":
                    light = l.get("mode")
            nozzle_info = [{"id": to_int(n.get("id")), "diameter": n.get("diameter"),
                            "type": n.get("type") or ""}
                           for n in dev.get("nozzle", {}).get("info", []) or []]
            loaded = []
            for e in dev.get("extruder", {}).get("info", []) or []:
                sn = to_int(e.get("snow"))
                if sn is None or sn == 0xFFFF:
                    continue
                hi, lo = sn >> 8, sn & 0xFF
                if hi in (254, 255):
                    loaded.append({"ext_id": to_int(e.get("id")), "src": "ext", "slot": hi})
                elif lo != 0xFF:
                    loaded.append({"ext_id": to_int(e.get("id")), "src": "ams", "ams": hi, "slot": lo})
            ext_state = to_int(dev.get("extruder", {}).get("state"))
            active_ext = (ext_state >> 4) & 0xF if ext_state is not None else None
            ipcam = p.get("ipcam") if isinstance(p.get("ipcam"), dict) else {}
            xcam = p.get("xcam") if isinstance(p.get("xcam"), dict) else {}

            # HMS-Meldungen (Health Management System) als Bambu-Code, z.B. 0700_2500_0002_0001
            hms = []
            for h in p.get("hms", []) or []:
                attr, code = to_int(h.get("attr"), 0), to_int(h.get("code"), 0)
                hms.append({
                    "code": f"{attr >> 16:04X}_{attr & 0xFFFF:04X}_{code >> 16:04X}_{code & 0xFFFF:04X}",
                    "level": code >> 16,      # 1 schwer, 2 ernst, 3 normal, 4 Info
                })

            up = p.get("upgrade_state") if isinstance(p.get("upgrade_state"), dict) else None
            upl = p.get("upload") if isinstance(p.get("upload"), dict) else None

            return {
                "state": p.get("gcode_state", "UNKNOWN"),
                "percent": p.get("mc_percent"),
                "layer": p.get("layer_num"),
                "layers": p.get("total_layer_num"),
                "remaining": p.get("mc_remaining_time"),
                "nozzles": nozzles,
                "nozzle_targets": nozzle_targets,
                "nozzle_targets_lr": per_nozzle_targets if len(per_nozzle_targets) == 2 else None,
                "bed": p.get("bed_temper"),
                "bed_target": p.get("bed_target_temper"),
                "stg_cur": to_int(p.get("stg_cur")),
                "upgrade_status": up.get("status") if up else None,
                "upload_status": upl.get("status") if upl else None,
                "dry_times": dry_times,
                "drying": drying,
                "job": p.get("subtask_name") or "-",
                "task_id": str(p.get("task_id") or p.get("job_id") or "") or None,
                "trays": trays,
                "ext": ext,
                "tray_now": p.get("ams", {}).get("tray_now") if isinstance(p.get("ams"), dict) else None,
                "ams_temp": ams_temp,
                "ams_humidity": ams_hum,
                "chamber": chamber,
                "wifi": p.get("wifi_signal"),
                "hms": hms,
                "print_error": to_int(p.get("print_error"), 0),
                "speed_level": to_int(p.get("spd_lvl")),
                "speed_pct": to_int(p.get("spd_mag")),
                "fans": {
                    "part": fan_pct(p.get("cooling_fan_speed")),
                    "aux": fan_pct(p.get("big_fan1_speed")),
                    "chamber": fan_pct(p.get("big_fan2_speed")),
                },
                "light": light,
                "nozzle_info": nozzle_info,
                "active_extruder": active_ext,
                "loaded": loaded,
                "sd_free_kb": to_int(ipcam.get("tl_external_free_kb")),
                "sd_total_kb": to_int(ipcam.get("tl_external_total_kb")),
                "sdcard": p.get("sdcard"),
                "ai": {k: xcam.get(k) for k in ("spaghetti_detector", "first_layer_inspector",
                                                "buildplate_marker_detector", "printing_monitor",
                                                "allow_skip_parts")},
                "ai_sensitivity": xcam.get("halt_print_sensitivity"),
            }


# --------------------------------------------------------------------------
# Sicherheitsprüfung: Was hindert am Abschalten?
# --------------------------------------------------------------------------
def busy_reasons(s, upgrade_ok, cooldown_temp):
    """Liefert eine Liste von Gründen (Schlüssel, Parameter), warum NICHT abgeschaltet
    werden darf. Leere Liste = alles ruhig. Text dazu: fmt_reason()."""
    r = []

    us = s["upgrade_status"]
    if us is None:
        r.append(("fw_unknown", {}))
    elif us not in upgrade_ok:
        r.append(("fw_busy", {"st": us}))

    ul = s["upload_status"]
    if ul is None:
        r.append(("upload_unknown", {}))
    elif str(ul).lower() != "idle":
        r.append(("upload_busy", {"st": ul}))

    if s["stg_cur"] is None:
        r.append(("stage_unknown", {}))
    elif s["stg_cur"] not in IDLE_STAGES:
        r.append(("stage_busy", {"stg": s["stg_cur"]}))

    if any(t > 0 for t in s["dry_times"]):
        r.append(("ams_drying", {}))

    if any(t and t > 0 for t in s["nozzle_targets"]):
        lr = s.get("nozzle_targets_lr")
        if lr:   # X2D: Extruder 1 = links, 0 = rechts
            r.append(("nozzle_heat_lr", {"l": f"{lr[1]:.0f}", "r": f"{lr[0]:.0f}"}))
        else:
            r.append(("nozzle_heat", {"t": "/".join(f"{t:.0f}" for t in s["nozzle_targets"])}))
    if s["bed_target"] is None:
        r.append(("bed_unknown", {}))
    elif s["bed_target"] > 0:
        r.append(("bed_heat", {"t": f"{s['bed_target']:.0f}"}))

    if not s["nozzles"]:
        r.append(("nozzle_unknown", {}))
    elif max(s["nozzles"]) >= cooldown_temp:
        n = s["nozzles"]
        if len(n) == 2:   # X2D: Extruder 1 = links (Haupt), Extruder 0 = rechts
            r.append(("nozzles_warm", {"l": f"{n[1]:.0f}", "r": f"{n[0]:.0f}"}))
        else:
            r.append(("nozzle_warm", {"t": "/".join(f"{t:.0f}" for t in n)}))

    return r


# --------------------------------------------------------------------------
# Merken, welcher Druck überwacht wird (übersteht Neustart/Stromausfall des Servers)
# --------------------------------------------------------------------------
class StateStore:
    def __init__(self, directory):
        self.path = Path(directory) / "state.json" if directory else None

    def load(self):
        if not self.path or not self.path.exists():
            return None
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as e:
            log(f"[Status] Gemerkter Zustand unlesbar ({e}) – wird ignoriert.")
            return None

    def save(self, data):
        if not self.path:
            return
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, self.path)          # atomar: nie eine halbe Datei
        except Exception as e:
            log(f"[Status] Konnte Zustand nicht speichern: {e}")


class RemainCache:
    """Merkt sich den letzten Restwert jeder Bambu-Spule (erkannt am RFID-Chip, tray_uuid).

    Das AMS schätzt den Rest nur, während eine Spule läuft. Nach dem Einschalten meldet
    es für noch nicht benutzte Spulen wieder 100 %. Eine Spule wird aber nie voller –
    deshalb zeigen wir den kleineren Wert aus "gemeldet" und "zuletzt gesehen" an.
    Reine Anzeige, hat mit der Abschaltlogik nichts zu tun."""
    MAX = 200                                  # so viele Spulen merken (älteste fliegen raus)

    def __init__(self, directory):
        self.path = Path(directory) / "remain.json" if directory else None
        self.data = {}
        if self.path and self.path.exists():
            try:
                self.data = {k: v for k, v in json.loads(self.path.read_text(encoding="utf-8")).items()
                             if isinstance(v, dict) and isinstance(v.get("remain"), int) and v["remain"] >= 1}
            except Exception as e:
                log(f"[Restwerte] Datei unlesbar ({e}) – fange neu an.")

    @staticmethod
    def _key(t):
        u = str(t.get("uuid") or "").upper()
        return u if re.fullmatch(r"[0-9A-F]{16,64}", u) and u.strip("0") else None

    @staticmethod
    def _valid(r):
        # 0 meldet das AMS auch, wenn es den Rest gerade nicht kennt (z. B. beim Hochfahren) –
        # das ist kein Messwert. Eine wirklich leere Spule merkt der Drucker ohnehin selbst.
        return isinstance(r, int) and 1 <= r <= 100

    def update(self, trays):
        changed = False
        now = int(time.time())
        for t in trays:
            k, r = self._key(t), t.get("remain")
            if not k or not self._valid(r):
                continue
            old = self.data.get(k)
            if old is None or r < old["remain"]:
                self.data[k] = {"remain": r, "ts": now}
                changed = True
            elif now - old.get("ts", 0) > 86400:        # Zeitstempel ab und zu auffrischen
                old["ts"] = now
                changed = True
        if changed:
            if len(self.data) > self.MAX:
                for k in sorted(self.data, key=lambda k: self.data[k].get("ts", 0))[:len(self.data) - self.MAX]:
                    del self.data[k]
            self._save()

    def reset(self, tray):
        """Gemerkten Wert einer Spule verwerfen und mit dem aktuell gemeldeten neu beginnen."""
        k = self._key(tray)
        if not k:
            return False
        self.data.pop(k, None)
        if self._valid(tray.get("remain")):
            self.data[k] = {"remain": tray["remain"], "ts": int(time.time())}
        self._save()
        return True

    def apply(self, trays):
        """Anzeige-Kopie: gemeldeten Wert durch den gemerkten ersetzen, wenn der kleiner ist."""
        out = []
        for t in trays:
            t = dict(t)
            k, r = self._key(t), t.get("remain")
            old = self.data.get(k) if k else None
            if old and self._valid(r) and old["remain"] < r:
                t["remain"] = old["remain"]
                t["remain_cached"] = True
            t.pop("uuid", None)                 # Spulen-ID nicht nach außen geben
            out.append(t)
        return out

    def _save(self):
        if not self.path:
            return
        try:
            tmp = self.path.with_suffix(".rtmp")
            tmp.write_text(json.dumps(self.data), encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception as e:
            log(f"[Restwerte] Konnte nicht speichern: {e}")


class NoStore:
    def load(self):
        return None

    def save(self, data):
        pass


# --------------------------------------------------------------------------
# Abschalt-Logik
# --------------------------------------------------------------------------
class AutoOff:
    ACTIVE = {"RUNNING", "PREPARE", "PAUSE", "SLICING"}

    def __init__(self, plug, cooldown_temp, delay_min, also_on_fail, dry_run,
                 notify, upgrade_ok, store=None, lang="de", catalog=None):
        self.plug = plug
        self.catalog = catalog or NoCatalog()
        self.lang = lang                     # Sprache der Pushover-Nachrichten
        self.store = store or NoStore()
        self.pending = self.store.load()     # gemerkte Überwachung aus der Zeit vor dem Neustart
        self.keep_on = False                 # "Ausschalten einmalig aussetzen"
        if self.pending and self.pending.get("watching"):
            # gleich anzeigen, nicht erst nach der Prüfung (sonst wirkt der Knopf kurz zurückgesetzt)
            self.keep_on = bool(self.pending.get("keep_on"))
            log(f"[Status] Gemerkte Überwachung gefunden: '{self.pending.get('job')}' "
                f"(Auftrag {self.pending.get('task_id')}) – prüfe nach Verbindung.")
        else:
            self.pending = None
        self.notify = notify
        self.cooldown_temp = cooldown_temp
        self.delay_s = delay_min * 60
        self.end_states = {"FINISH"} | ({"FAILED"} if also_on_fail else set())
        self.dry_run = dry_run
        self.upgrade_ok = upgrade_ok
        self.reset()

    def set_keep_on(self, value):
        """Ausschalten nach dem aktuell überwachten Druck einmalig aussetzen (oder zurücknehmen)."""
        if value and not (self.watching or self.pending):
            return False
        if bool(value) != self.keep_on:
            self.keep_on = bool(value)
            log(f"[AutoOff] Ausschalten einmalig aussetzen: {'JA' if self.keep_on else 'nein'} "
                f"(Druck '{self.job if self.watching else (self.pending or {}).get('job')}').")
            if self.watching:
                self._save()
            elif self.pending:
                self.pending["keep_on"] = self.keep_on
                self.store.save(self.pending)
        return True

    def reset(self):
        self.watching = False        # wurde ein Druck beobachtet?
        self.job = "-"
        self.quiet_since = None      # seit wann ist ALLES ruhig?
        self.last_reasons = None
        self.notified_reasons = set()
        self.confirm_at = None       # Zeitpunkt der Kontroll-Statusanfrage
        self.hold = getattr(self, "hold", None)   # Rückfrage "gerade nicht abschalten" (Aufräumen)
        self.error_notified = False
        self.task_id = None
        self.hms_seen = set()

    def _events(self, s):
        """Pushover bei Druckende, Abbruch/Fehler, Pause und neuen Fehlermeldungen."""
        st, prev = s["state"], getattr(self, "last_state", None)
        self.last_state = st
        if st == "UNKNOWN":
            return
        job = s["job"]
        if prev in self.ACTIVE and prev != st and st in ("PAUSE", "FAILED"):
            errs = printer_errors(s, self.catalog, "de")
            log(f"[AutoOff] {st} – Meldungen: {describe_errors(errs) or 'keine'}, Stufe {s.get('stg_cur')}")
        if prev in self.ACTIVE and prev != st:
            L = self.lang
            errs = printer_errors(s, self.catalog, L)
            keep = self.keep_on and self.watching and st in self.end_states
            if st == "FINISH":
                self.notify.send(tr("po_finish_t", L),
                                 tr("po_finish_keep", L, job=job) if keep else
                                 tr("po_finish", L, job=job, min=f"{self.delay_s / 60:.0f}"),
                                 "prio_finish")
            elif st == "FAILED":
                note = tr("po_failed_keep" if keep else
                          "po_failed_on" if "FAILED" not in self.end_states else "po_failed_off", L)
                why = (" " + tr("po_reason", L, why=describe_errors(errs, L))) if errs else ""
                self.notify.send(tr("po_failed_t", L), tr("po_failed", L, job=job) + why + note,
                                 "prio_failed", **self._link(errs, L))
            elif st == "PAUSE":
                stg = s.get("stg_cur")
                parts = []
                if stg not in IDLE_STAGES | {None}:
                    parts.append(stage_name(stg, L))
                if errs:
                    parts.append(describe_errors(errs, L))
                why = " – ".join(parts) or tr("po_unknown", L)
                by_user = stg == 16                         # selbst pausiert -> still
                self.notify.send(tr("po_pause_t", L), tr("po_pause", L, job=job, why=why),
                                 "prio_pause_user" if by_user else "prio_pause", **self._link(errs, L))
        if st in self.ACTIVE:
            for h in s.get("hms", []):
                if h["level"] in (1, 2) and h["code"] not in self.hms_seen:
                    self.hms_seen.add(h["code"])
                    txt = self.catalog.text(h["code"], self.lang)
                    self.notify.send(tr("po_hms_t", self.lang),
                                     tr("po_hms_txt" if txt else "po_hms", self.lang,
                                        job=job, code=h["code"], text=txt or ""), "prio_hms",
                                     url=error_url(h["code"], self.lang), url_title=tr("po_link", self.lang))

    @staticmethod
    def _link(errs, lang):
        """Pushover-Link zur ersten Meldung (die wichtigste steht vorn)."""
        if not errs:
            return {}
        return {"url": errs[0]["url"], "url_title": tr("po_link", lang)}

    def _save(self):
        self.store.save({"watching": self.watching, "job": self.job,
                         "task_id": self.task_id, "keep_on": self.keep_on and self.watching,
                         "saved": time.time()})

    def clear(self):
        """Überwachung beenden und das auch dauerhaft vermerken."""
        self.reset()
        self.keep_on = False
        self.pending = None
        self._save()

    def _resume_check(self, s):
        """Nach Neustart: nur weitermachen, wenn der Drucker GENAU diesen Auftrag meldet."""
        if s["state"] == "UNKNOWN" or not s["task_id"]:
            return False                      # noch keine vollständigen Daten – abwarten
        p = self.pending
        self.pending = None
        if s["task_id"] == p.get("task_id") and (s["state"] in self.ACTIVE
                                                 or s["state"] in self.end_states):
            self.watching = True
            self.job = p.get("job") or s["job"]
            self.task_id = s["task_id"]
            self.keep_on = bool(p.get("keep_on"))
            log(f"[Status] Überwachung von '{self.job}' nach Neustart fortgesetzt "
                f"(Drucker meldet {s['state']}). Wartezeit beginnt von vorn.")
        else:
            log(f"[Status] Gemerkte Überwachung verworfen – Drucker meldet anderen Auftrag "
                f"oder Status ({s['state']}, Auftrag {s['task_id']}).")
            self.keep_on = False
            self._save()
        return True

    def info(self, now, lang="de"):
        """Kurzer Text für das Webinterface: Was hat die Automatik vor?"""
        txt = self._info(now, lang)
        if self.keep_on and (self.watching or self.pending):
            txt += tr("auto_keep", lang)
        return txt

    def _info(self, now, lang):
        if self.pending:
            return tr("auto_pending", lang, job=self.pending.get("job"))
        if not self.watching:
            return tr("auto_none", lang)
        if self.quiet_since is not None and not self.keep_on:
            left = max(0, self.delay_s - (now - self.quiet_since))
            return tr("auto_quiet", lang, min=f"{left / 60:.0f}")
        if self.last_reasons:
            return tr("auto_waiting", lang, reasons=fmt_reasons(self.last_reasons, lang))
        return tr("auto_watching", lang, job=self.job)

    def check(self, s, now, last_msg, request_push):
        st = s["state"]

        # 0. Nach Neustart: gemerkte Überwachung prüfen
        if self.pending and not self._resume_check(s):
            return

        self._events(s)

        # 1. Druck läuft -> beobachten, jede Abschaltplanung verwerfen
        if st in self.ACTIVE:
            new_job = not self.watching or s["task_id"] != self.task_id
            if not self.watching:
                log(f"[AutoOff] Druck erkannt: {s['job']} – wird überwacht.")
            elif self.quiet_since or self.last_reasons is not None:
                log("[AutoOff] Drucker wieder aktiv – Abschalten abgebrochen.")
            seen = self.hms_seen
            prev_task = self.task_id if self.watching else None
            self.reset()
            if not new_job:
                self.hms_seen = seen          # gleiche Meldung nicht erneut schicken
            self.watching = True
            self.job = s["job"]
            self.task_id = s["task_id"]
            if new_job:
                if self.keep_on and prev_task and s["task_id"] and prev_task != s["task_id"]:
                    log("[AutoOff] Neuer Auftrag – 'einmalig anlassen' gilt nur für den vorigen, zurückgesetzt.")
                    self.keep_on = False
                self._save()
            return

        if not self.watching:
            return

        # 1b. Ausschalten einmalig ausgesetzt -> Druck ist zu Ende, Überwachung beenden
        if self.keep_on and st in self.end_states:
            log(f"[AutoOff] {st} – Ausschalten wie gewünscht einmalig ausgesetzt, Steckdose bleibt an.")
            self.clear()
            return

        # 2. Kein ordentliches Druckende -> nichts tun (z.B. IDLE, unbekannt)
        if st not in self.end_states:
            if self.last_reasons != [("status", {"st": st})]:
                log(f"[AutoOff] Status {st} – kein Abschalten.")
                self.last_reasons = [("status", {"st": st})]
            self.quiet_since = None
            self.confirm_at = None
            return

        # 3. Alle Sicherheitsprüfungen
        reasons = busy_reasons(s, self.upgrade_ok, self.cooldown_temp)
        if reasons:
            if reasons != self.last_reasons:
                log(f"[AutoOff] {st} – warte, weil: {fmt_reasons(reasons)}")
                self.last_reasons = reasons
            # Wichtige Gründe (nicht bloß Abkühlen) einmalig melden
            important = [r for r in reasons if r[0] not in ("nozzles_warm", "nozzle_warm")]
            new = {fmt_reason(r) for r in important} - self.notified_reasons
            if new:
                self.notified_reasons |= new
                self.notify.send(tr("po_delayed_t", self.lang),
                                 tr("po_delayed", self.lang, job=self.job,
                                    reasons=fmt_reasons(important, self.lang)), "prio_delayed")
            self.quiet_since = None   # Wartezeit beginnt von vorn
            self.confirm_at = None
            return

        # 4. Alles ruhig -> Wartezeit läuft
        if self.quiet_since is None:
            self.quiet_since = now
            self.last_reasons = []
            log(f"[AutoOff] {st} – alles ruhig. Schalte ab, wenn das "
                f"{self.delay_s / 60:.0f} min so bleibt.")
            return
        if now - self.quiet_since < self.delay_s:
            return

        # 5. Kontrolle: frischen Gesamtstatus anfordern und abwarten
        if self.confirm_at is None:
            self.confirm_at = now
            request_push()
            log("[AutoOff] Wartezeit vorbei – fordere frischen Status zur Kontrolle an ...")
            return
        if last_msg < self.confirm_at + 1:
            if now - self.confirm_at > 120:
                log("[AutoOff] Keine frische Antwort vom Drucker – frage erneut.")
                self.confirm_at = None
            return
        # (die Prüfungen oben liefen bereits mit den frischen Daten)

        # 6. Schalten – aber nie, während auf dem USB-Stick gelöscht wird
        if self.hold and self.hold():
            log("[AutoOff] Aufnahmen werden gerade aufgeräumt – Abschalten wartet.")
            return
        n = s["nozzles"]
        noz = (f"{n[1]:.0f}/{n[0]:.0f}" if len(n) == 2 else "/".join(f"{t:.0f}" for t in n))
        if self.dry_run:
            log(f"[AutoOff] TESTMODUS: Würde jetzt Steckdose AUSSCHALTEN "
                f"(Düsen {noz} °C). Es wird nichts geschaltet.")
            self.notify.send(tr("po_test_t", self.lang),
                             tr("po_test", self.lang, job=self.job, noz=noz), "prio_testmode")
        else:
            try:
                log(f"[AutoOff] Schalte Steckdose AUS (Düsen {noz} °C) ...")
                result = self.plug.off()
                log(f"[AutoOff] Steckdose meldet: {result}")
                self.notify.send(tr("po_off_t", self.lang),
                                 tr("po_off", self.lang, job=self.job, noz=noz, res=result),
                                 "prio_off")
            except Exception as e:
                log(f"[AutoOff] Fehler beim Schalten: {e} – nächster Versuch gleich.")
                if not self.error_notified:
                    self.error_notified = True
                    self.notify.send(tr("po_swerr_t", self.lang), tr("po_swerr", self.lang, e=e),
                                     "prio_switch_error")
                self.confirm_at = None
                return
        self.clear()


# --------------------------------------------------------------------------
# Webinterface (nur 127.0.0.1 – nginx leitet intern weiter)
# --------------------------------------------------------------------------
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402

WEB_PAGE = r"""<!DOCTYPE html>
<html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>X2D</title>
<script>try{var t=localStorage.getItem("x2d_theme");if(t==="light"||t==="dark")document.documentElement.dataset.theme=t}catch(e){}</script>
<style>
:root{--bg:#f4f4f2;--card:#fff;--fg:#1d1d1b;--mut:#6b6b66;--line:#e2e2de;--acc:#2f6f4f;--warn:#a3541c;--bad:#a12d2d;color-scheme:light}
:root[data-theme=dark]{--bg:#161615;--card:#20201e;--fg:#ececea;--mut:#9a9a94;--line:#33332f;--acc:#5fae84;--warn:#e08a4c;--bad:#e06a6a;color-scheme:dark}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){--bg:#161615;--card:#20201e;--fg:#ececea;--mut:#9a9a94;--line:#33332f;--acc:#5fae84;--warn:#e08a4c;--bad:#e06a6a;color-scheme:dark}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:720px;margin:0 auto;padding:20px 16px 40px}
.head{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap;margin-bottom:18px}
.toggles{display:flex;gap:8px;flex-wrap:wrap;justify-content:flex-end}
h1{font-size:20px;margin:0 0 2px}.sub{color:var(--mut);font-size:13px}
.lang{display:flex;border:1px solid var(--line);border-radius:8px;overflow:hidden;flex:none}
.lang button{padding:4px 10px;border:0;border-radius:0;font-size:13px;background:var(--card);color:var(--mut)}
.lang button.sel{background:var(--acc);color:#fff}
@keyframes spin{to{transform:rotate(360deg)}}.spin svg{animation:spin .8s linear infinite}.lang button svg{display:block}.lang button{display:flex;align-items:center;min-height:28px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin-bottom:12px}
.row{display:flex;justify-content:space-between;gap:12px;padding:4px 0}.row>span:first-child{color:var(--mut)}
.state{font-size:22px;font-weight:600}.job{color:var(--mut);word-break:break-all}
.bar{height:8px;background:var(--line);border-radius:4px;overflow:hidden;margin:10px 0 4px}.bar>div{height:100%;background:var(--acc);width:0}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:8px}
.t{border:1px solid var(--line);border-radius:8px;padding:8px 10px}.t b{display:block;font-size:18px}.t small{color:var(--mut)}
.trays{display:flex;gap:8px;flex-wrap:wrap}.tray{flex:1;min-width:70px;border:1px solid var(--line);border-radius:8px;padding:8px;text-align:center;font-size:13px}
.tray.now{outline:2px solid var(--acc)}.tray{position:relative}
.badge{position:absolute;top:4px;right:5px;font-size:11px;font-weight:600;color:var(--acc);border:1px solid var(--acc);border-radius:6px;padding:0 4px;line-height:15px}
.t .fil{display:flex;align-items:center;gap:5px;margin-top:4px;font-size:12px;color:var(--mut)}.t .fil i{width:10px;height:10px;border-radius:50%;border:1px solid var(--line);flex:none}#ext .tray{flex:0 0 calc(25% - 6px)}.chip{width:28px;height:28px;border-radius:50%;margin:0 auto 4px;border:1px solid var(--line)}
.plug{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
.pstate{font-size:20px;font-weight:600}.on{color:var(--acc)}.off{color:var(--mut)}
button{font:inherit;padding:10px 18px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--fg);cursor:pointer}
button.primary{background:var(--acc);border-color:var(--acc);color:#fff}
#btnKeep{padding:6px 12px;font-size:14px}#btnKeep.sel{border-color:var(--warn);color:var(--warn)}button:disabled{opacity:.5;cursor:default}
.msg{margin-top:10px;font-size:14px}.msg.err{color:var(--bad)}.msg.ok{color:var(--acc)}
.auto{color:var(--mut);font-size:14px}.warn{color:var(--warn)}
.card.err{border-color:var(--bad)}.e{padding:6px 0;border-top:1px solid var(--line)}.e:first-child{border-top:0}
.e b{color:var(--bad)}.e small{color:var(--mut)}.e small a{color:inherit;text-decoration:underline;text-underline-offset:2px}.e small a:hover{color:var(--fg)}.e .lvl1,.e .lvl2{color:var(--bad)}.e .lvl4{color:var(--mut)}.e .lvl3{color:var(--warn)}
.t .sub{display:block;color:var(--mut);font-size:12px;margin-top:2px}.t.act{outline:2px solid var(--acc)}
.pills{display:flex;flex-wrap:wrap;gap:8px 6px;margin-top:8px}
.pill{display:inline-block;padding:2px 9px;border-radius:10px;font-size:12px;line-height:1.5;border:1px solid var(--line)}
.pill.on{border-color:var(--acc);color:var(--acc)}.pill.off{color:var(--mut)}
.fl{display:flex;gap:10px;align-items:center;padding:8px 0;border-top:1px solid var(--line)}.fl .chip{width:20px;height:20px;margin:0;flex:none;box-shadow:inset 0 0 0 1px var(--line)}
.fl .grow{flex:1;min-width:0}.fl .grow>small{white-space:nowrap}.fl select{padding:2px 4px;font-size:12px;border-radius:6px;background:var(--card);color:var(--fg);border:1px solid var(--line);margin-left:4px}
.amp{width:12px;height:12px;border-radius:50%;flex:none;display:inline-block}.ampc{width:12px;flex:none;display:flex}
.qty{width:150px;flex:none;line-height:1.2}.qty b{font-size:15px}.qty small{font-size:12px;color:var(--mut)}
.qbar{height:5px;border-radius:3px;background:var(--line);margin-top:5px;overflow:hidden}.qbar i{display:block;height:100%;border-radius:3px}
.qbar i.g{background:#3fae5c}.qbar i.y{background:#e0b23c}.qbar i.r{background:#d9534f}
.ftools select{min-width:0;max-width:45%}@media(max-width:520px){.qty{width:104px}.qty b{font-size:14px}.qty small{font-size:11px}.fl{gap:8px}}
.fctl{display:flex;flex-wrap:wrap;align-items:center;gap:4px;margin-top:5px}.fctl select,.fctl button{margin-left:0!important}.amp.g{background:#3fae5c}.amp.y{background:#e0b23c}.amp.r{background:#d9534f}
.nr{display:flex;align-items:center;gap:2px}.emptyl{margin-top:8px}.emptyl summary{cursor:pointer}.fl small{color:var(--mut)}.fl button{padding:3px 9px;font-size:12px;margin-left:4px}
.bars{display:flex;align-items:flex-end;gap:6px;height:90px;margin:8px 0 4px}.bars div{flex:1;background:var(--acc);border-radius:4px 4px 0 0;min-height:2px;position:relative}
.bars span{position:absolute;bottom:-18px;left:0;right:0;text-align:center;font-size:10px;color:var(--mut)}.bars b{position:absolute;top:-16px;left:0;right:0;text-align:center;font-size:10px;font-weight:400;color:var(--mut)}
.kv{display:flex;justify-content:space-between;padding:3px 0;font-size:14px}
.rechead{display:flex;justify-content:space-between;align-items:center;gap:8px}#btnRec,#btnFil,.hidebtn,.btnlink{padding:5px 12px;font-size:14px}
.btnlink{display:inline-block;border:1px solid var(--line);border-radius:8px;color:var(--fg);text-decoration:none;background:var(--card)}.btnlink:hover{border-color:var(--acc)}
.filmode .card:not(#filcard){display:none!important}.filmode .dashonly{display:none}.filmode #filcard{display:block!important}.filmode main{max-width:1000px}
#filmsg{position:fixed;left:50%;bottom:20px;transform:translateX(-50%);z-index:20;margin:0;padding:8px 16px;border-radius:10px;background:var(--card);
 box-shadow:0 4px 18px rgba(0,0,0,.35);border:1px solid var(--line);max-width:90vw;pointer-events:none}#filmsg:empty{display:none}
.ftools{display:flex;gap:8px;margin:6px 0 4px}.ftools input{flex:1;padding:7px 10px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--fg);font-size:15px}
.ftools select{padding:6px;border-radius:8px;border:1px solid var(--line);background:var(--card);color:var(--fg)}
.rg{display:flex;gap:10px;align-items:flex-start;padding:10px 0;border-top:1px solid var(--line);cursor:pointer}.rg:first-child{border-top:0}
.rg img,.rg .noimg{width:96px;height:54px;object-fit:cover;border-radius:6px;background:var(--line);flex:none}
.rg .tag{display:inline-block;margin-left:6px;padding:0 6px;border:1px solid var(--warn);color:var(--warn);border-radius:10px;font-size:11px}
.parts{display:none;margin:0 0 8px 106px;font-size:13px}.parts.open{display:block}.parts div{display:flex;justify-content:space-between;gap:8px;padding:3px 0;border-top:1px dashed var(--line)}
.parts a{color:var(--acc);text-decoration:none;margin-left:10px}.parts a:hover{text-decoration:underline}
#recs .auto{margin:8px 0}#filper{padding:3px 6px;border-radius:6px;background:var(--card);color:var(--fg);border:1px solid var(--line);font-size:13px}.tlnav{display:flex;align-items:center;gap:8px;flex-wrap:wrap;padding-top:10px;border-top:1px solid var(--line)}.tlnav button{padding:4px 10px;font-size:13px}.tlnav span{flex:1;text-align:center}
#tlall{position:fixed;inset:0;background:rgba(0,0,0,.6);display:flex;align-items:center;justify-content:center;z-index:8;padding:12px}
.tlbox2{background:var(--card);border-radius:10px;padding:14px;width:100%;max-width:620px;max-height:85vh;overflow:auto}#tlallList .auto{margin:4px 0}.tlbox2 .rechead{position:sticky;top:-14px;background:var(--card);padding:6px 0 8px;z-index:1}#tlclose{padding:2px 10px}#tlq{width:100%;box-sizing:border-box;margin:4px 0 2px;padding:7px 10px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--fg);font-size:15px}#recs .sec{font-weight:600;margin:10px 0 2px}#player{position:fixed;inset:0;background:rgba(0,0,0,.75);display:flex;align-items:center;justify-content:center;z-index:9;padding:12px}
.pbox{background:var(--card);border-radius:10px;padding:10px;max-width:960px;width:100%;position:relative}.pbox video{width:100%;max-height:75vh;background:#000;border-radius:6px}
.pv{position:relative;background:#000;border-radius:6px;overflow:hidden}.pv video{width:100%;max-height:72vh;display:block;background:#000}.pv video.hid{display:none}
.pctl{display:flex;align-items:center;gap:8px;margin-top:8px}.pctl input{flex:1;accent-color:var(--acc)}.pctl button{padding:3px 10px;min-width:38px}.pctl select{padding:3px;border-radius:6px;background:var(--card);color:var(--fg);border:1px solid var(--line)}
#ptime{white-space:nowrap;font-variant-numeric:tabular-nums}.pbox:fullscreen{max-width:none;display:flex;flex-direction:column;justify-content:center}.pbox:fullscreen .pv video{max-height:85vh}
.gact{margin-top:4px;font-size:13px}.gact a{color:var(--acc);text-decoration:none;margin-right:14px}.gact a:hover{text-decoration:underline}
#pclose{position:absolute;top:-14px;right:-6px;border-radius:50%;width:30px;height:30px;padding:0}
.rst{position:absolute;top:3px;left:3px;padding:0 4px;font-size:13px;line-height:16px;border:0;background:transparent;color:var(--mut);cursor:pointer}.rst:hover{color:var(--fg)}.rem{height:4px;background:var(--line);border-radius:2px;margin:6px 4px 0;overflow:hidden}.rem>div{height:100%;background:var(--acc)}
</style></head><body><main>
<div class="head"><div><h1>Bambu Lab X2D</h1><div class="sub" id="sub">…</div></div>
<div class="toggles"><div class="lang"><button id="refresh"><svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M20 12a8 8 0 1 1-2.34-5.66"/><path d="M20 4v5h-5"/></svg></button></div>
<div class="lang"><button id="tauto"><svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="12" rx="1.5"/><path d="M9 20h6M12 16v4"/></svg></button><button id="tlight"><svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg></button><button id="tdark"><svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M20 14.5A8 8 0 0 1 9.5 4a8 8 0 1 0 10.5 10.5z"/></svg></button></div>
<div class="lang"><button id="lde">DE</button><button id="len">EN</button></div></div></div>

<div class="card"><div class="plug">
 <div><div class="auto" data-t="plug">Steckdose</div><div class="pstate" id="plug">–</div></div>
 <div><button class="primary" id="btnOn" data-t="on">Einschalten</button> <button id="btnOff" data-t="off">Ausschalten</button></div>
</div><div class="msg" id="msg"></div>
<div class="auto" id="auto" style="margin-top:8px"></div>
<div id="keepbox" style="display:none;margin-top:10px"><button id="btnKeep"></button></div>
<div class="auto warn" id="lock" style="margin-top:4px"></div></div>

<div class="card err" id="errbox" style="display:none"><div class="auto" style="margin-bottom:6px" data-t="errors">Meldungen des Druckers</div><div id="errs"></div></div>

<div class="card" id="offcard" style="display:none"><div class="state" id="offtitle"></div><div class="auto" id="offtext"></div></div>

<div id="live">
<div class="card"><div class="state" id="state">–</div><div class="job" id="job"></div>
<div class="auto" id="stage" style="margin-top:4px"></div>
<div class="bar"><div id="bar"></div></div>
<div class="row"><span data-t="progress">Fortschritt</span><span id="pct">–</span></div>
<div class="row"><span data-t="layer">Schicht</span><span id="layer">–</span></div>
<div class="row"><span data-t="remaining">Restzeit</span><span id="rest">–</span></div>
<div class="row" id="etarow" style="display:none"><span data-t="eta">Fertig um</span><span id="eta">–</span></div></div>

<div class="card"><div class="grid" id="temps"></div></div>
<div class="card"><div class="auto" style="margin-bottom:6px" data-t="details">Details</div><div id="details"></div></div>
<div class="card"><div class="auto" id="amsinfo" style="margin-bottom:8px">AMS</div><div class="trays" id="trays"></div>
<div id="extbox" style="display:none"><div class="auto" style="margin:14px 0 8px" data-t="extspool">Externe Spule</div><div class="trays" id="ext"></div></div></div>
<div class="card" id="filcard" style="display:none"><div class="rechead"><span class="auto" data-t="fil">Filament</span><span class="dashonly"><a id="filOpen" class="btnlink" href="filament" target="_blank" rel="noopener" data-t="filOpen">Öffnen ↗</a></span><span style="display:none"><button id="btnFilHide"></button><button id="btnFil"></button></span></div><div class="msg" id="filmsg"></div><div id="fil"></div></div>
<div class="card" id="reccard" style="display:none"><div class="rechead"><span class="auto" data-t="recs">Aufnahmen</span><span><button id="btnRecHide" class="hidebtn" data-t="collapse" style="display:none">Einklappen</button> <button id="btnRec" data-t="recShow">Anzeigen</button></span></div><div id="recs"></div></div>
<div id="tlall" style="display:none"><div class="tlbox2"><div class="rechead"><b data-t="tlAllT">Alle Zeitraffer</b><button id="tlclose">✕</button></div>
<input type="search" id="tlq" autocomplete="off"><div class="auto" id="tlcount"></div><div id="tlallList"></div></div></div>
<div id="player" style="display:none"><div class="pbox"><button id="pclose" aria-label="close">✕</button><div class="pv"><video id="pv0" playsinline preload="auto"></video><video id="pv1" playsinline preload="auto"></video></div>
<div class="pctl"><button id="pplay">▶</button><input type="range" id="pseek" min="0" max="1" step="1" value="0"><span id="ptime" class="auto">0:00 / 0:00</span>
<select id="prate"><option value="1">1×</option><option value="2">2×</option><option value="4">4×</option><option value="8">8×</option><option value="16">16×</option></select><button id="pfull">⛶</button></div>
<div class="auto" id="pname"></div></div></div>
</div>
</main>
<script>
const $=id=>document.getElementById(id);let busy=false,last=null;
// Alles, was vom Drucker kommt, als Text behandeln (Schutz vor eingeschleustem HTML/JS)
const esc=v=>String(v??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const col=c=>/^[0-9A-Fa-f]{6}$/.test(c||"")?c:"888888";
const n0=v=>Number.isFinite(+v)?+v:null;
const I={
 de:{loc:"de-DE",plug:"Steckdose",on:"Einschalten",off:"Ausschalten",errors:"Meldungen des Druckers",progress:"Fortschritt",layer:"Schicht",
  remaining:"Restzeit",eta:"Fertig um",details:"Details",extspool:"Externe Spule",collapse:"Einklappen",slot:"Fach",fil:"Filament",filNow:"Im Drucker",filStock:"Bestand",filStats:"Statistik",filShelf:"Regal",filEmptyN:"leere Spulen ausgetragen",
  filChip:"Chip – läuft automatisch",filNoRoll:"ohne Chip – Rolle nicht eingetragen",filOpen:"Öffnen ↗",filRolls:"Rollen",filWorst:"am wenigsten",filLow:"unter 50 %",filSearch:"Suchen: Material, Farbe, Fach …",filSortSlot:"nach Ort",filSortLow:"wenig Rest zuerst",filSortHigh:"viel Rest zuerst",filSortName:"nach Name",
  filNewRoll:"Neue Rolle eintragen",filNewRoll2:"Neue Rolle",filSize:"Rollengröße",filEmptyList:"Leere Rollen",filUsedSp:"verbraucht",filEmptied:"ausgetragen",filRestore:"zurückholen",filNewQ:"Gewicht der neuen Rolle in Gramm:",
  filRemainQ:"Restmenge in Gramm:",filEdit:"Rest ändern",filEmpty:"leer",filEmptyQ:"Diese Spule als leer austragen?",filCalcT:"mitgerechnet aus den Druckdateien",
  filSlotEmpty:"leer",filExt:"Extern",filSeen:"zuletzt gesehen",filNone:"Noch keine Spulen erfasst.",filPrints:"Drucke",filOk:"fertig",filFail:"abgebrochen",
  filHours:"Druckzeit",filUsed:"Verbrauch gesamt",filMonth:"Verbrauch pro Monat",filDay:"Verbrauch pro Tag",filAll:"Gesamt",filByMat:"Nach Material",filByCol:"Nach Farbe",filRecent:"Letzte Drucke",
  filSum:"Vorrat nach Material und Farbe",filSrcFile:"laut Druckdatei",filSrcAms:"laut AMS",drying:"trocknet",left:"noch",recs:"Aufnahmen",recShow:"Anzeigen",recReload:"Aktualisieren",recLoading:"Lese USB-Stick …",recErr:"USB-Stick nicht lesbar",recNone:"Keine Aufnahmen auf dem USB-Stick.",
  recKeep:"Volle Aufnahmen der letzten {n} Drucke bleiben, ältere werden gelöscht.",recKeepDry:"Testmodus: Es wird nichts gelöscht, das Log zeigt nur, was weg würde.",recNoClean:"Aufräumen ist aus.",
  recParts:"Teile",recPlayAll:"Ganzen Druck abspielen",recPart:"Teil",recUntil:"bis",recDel:"wird gelöscht",recDelDry:"würde gelöscht",recPlay:"Abspielen",recTl:"Zeitraffer",tlNewer:"Neuere",tlOlder:"Ältere",tlOf:"von",tlAll:"Alle anzeigen",tlAllT:"Alle Zeitraffer",tlSearch:"Suchen: Name, Datum (z. B. Brick, 05.12., Samstag)",tlNone:"Nichts gefunden.",recBackup:"Backup",recBackupFiles:"Dateien gesichert",recBackupLast:"zuletzt geprüft",recBackupNoTarget:"Ziel nicht erreichbar (NAS aus?) – nächster Versuch",recBackupErr:"letzter Versuch fehlgeschlagen (siehe Log)",recFull:"Volle Aufnahmen",
  recNoTl:"Keine Zeitraffer auf dem USB-Stick. Beim Senden in Bambu Studio (Symbol neben „Zeitraffer“) oder in Bambu Handy „Extern“ als Ziel wählen – ist der Stick voll, landen sie sonst intern.",last:"zuletzt",rst:"↺",rstT:"Zurücksetzen: gemerkten Wert verwerfen (z. B. nach einem Refill mit alten Chips)",rstQ:"Gemerkten Restwert dieser Spule verwerfen? Danach gilt wieder der Wert des Druckers.",lastT:"Letzter bekannter Wert – das AMS schätzt neu, sobald die Spule wieder läuft",connected:"Drucker verbunden",unreach:"Drucker nicht erreichbar",
  dry:"Testmodus",noserver:"Keine Verbindung zum Server",unknown:"unbekannt",automatic:"Automatik",locked:"Ausschalten gesperrt",
  starting:"Drucker startet …",startingT:"Die Steckdose ist an. Sobald der Drucker hochgefahren ist (ca. 1–2 Minuten), erscheinen hier wieder alle Werte.",
  isoff:"Aus",isoffT:"Drucker ist ausgeschaltet. Zum Starten oben auf „Einschalten“ klicken.",nores:"Nicht erreichbar",noresT:"Weder Drucker noch Steckdose antworten.",
  states:{IDLE:"Bereit",PREPARE:"Vorbereitung",RUNNING:"Druckt",PAUSE:"Pausiert",FINISH:"Fertig",FAILED:"Fehlgeschlagen",UNKNOWN:"Unbekannt"},
  lvl:{1:"Fehler",2:"Warnung",3:"Hinweis",4:"Hinweis"},msgword:"Meldung",printerr:"Druckfehler",lookup:"Für die Erklärung bei Bambu Lab auf den Code klicken.",
  now:"Gerade",clock:" Uhr",tomorrow:"morgen ",nl:"Düse links (Haupt)",nr:"Düse rechts",nz:"Düse",bed:"Bett",chamber:"Kammer",printing:"druckt",
  ntype:{HS:"Gehärteter Stahl",HH:"Gehärteter Stahl, High Flow",SS:"Edelstahl"},
  speed:"Geschwindigkeit",speeds:{1:"Leise",2:"Standard",3:"Sport",4:"Ludicrous"},fans:"Lüfter",fpart:"Bauteil",faux:"Hilfslüfter",fch:"Kammer",
  light:"Kammerlicht",lon:"an",loff:"aus",sd:"Speicher (USB)",free:"frei von",none:"keine",wifi:"WLAN-Signal",wq:["gut","ok","schwach"],
  ai:"KI-Funktionen",sens:"Empfindlichkeit",sensv:{low:"niedrig",medium:"mittel",high:"hoch"},
  ain:{spaghetti_detector:"Spaghetti-Erkennung",first_layer_inspector:"Erstschicht-Prüfung",buildplate_marker_detector:"Druckplatten-Erkennung",printing_monitor:"Drucküberwachung",allow_skip_parts:"Teile überspringen"},
  rh:"% rF",empty:"leer",extshort:"extern",slotw:"Slot",light_t:"Hell",dark_t:"Dunkel",refresh_t:"Jetzt aktualisieren",auto_t:"Automatisch (wie Gerät)",confirm:"Drucker wirklich ausschalten? (nur wenn alles ruhig ist)",error:"Fehler",
  keep:"Nach diesem Druck anlassen",keepOff:"Doch automatisch ausschalten",keepT:"Einmalig: Die Steckdose bleibt nach diesem Druck an, z. B. wenn gleich der nächste Druck folgt."},
 en:{loc:"en-GB",plug:"Smart plug",on:"Switch on",off:"Switch off",errors:"Printer messages",progress:"Progress",layer:"Layer",
  remaining:"Remaining",eta:"Finished at",details:"Details",extspool:"External spool",collapse:"Collapse",slot:"slot",fil:"Filament",filNow:"In the printer",filStock:"Stock",filStats:"Statistics",filShelf:"Shelf",filEmptyN:"empty spools removed",
  filChip:"chip – tracked automatically",filNoRoll:"no chip – roll not registered",filOpen:"Open ↗",filRolls:"rolls",filWorst:"lowest",filLow:"below 50 %",filSearch:"Search: material, colour, slot …",filSortSlot:"by location",filSortLow:"least left first",filSortHigh:"most left first",filSortName:"by name",
  filNewRoll:"Register new roll",filNewRoll2:"New roll",filSize:"Roll size",filEmptyList:"Empty rolls",filUsedSp:"used",filEmptied:"removed",filRestore:"restore",filNewQ:"Weight of the new roll in grams:",
  filRemainQ:"Remaining amount in grams:",filEdit:"Edit amount",filEmpty:"empty",filEmptyQ:"Mark this spool as empty?",filCalcT:"calculated from the print files",
  filSlotEmpty:"empty",filExt:"External",filSeen:"last seen",filNone:"No spools recorded yet.",filPrints:"Prints",filOk:"finished",filFail:"cancelled",
  filHours:"Print time",filUsed:"Total used",filMonth:"Usage per month",filDay:"Usage per day",filAll:"All time",filByMat:"By material",filByCol:"By colour",filRecent:"Recent prints",
  filSum:"Stock by material and colour",filSrcFile:"from print file",filSrcAms:"from AMS",drying:"drying",left:"remaining",recs:"Recordings",recShow:"Show",recReload:"Reload",recLoading:"Reading USB stick …",recErr:"USB stick not readable",recNone:"No recordings on the USB stick.",
  recKeep:"Full recordings of the last {n} prints are kept, older ones are deleted.",recKeepDry:"Test mode: nothing is deleted, the log only shows what would go.",recNoClean:"Cleanup is off.",
  recParts:"parts",recPlayAll:"Play whole print",recPart:"Part",recUntil:"until",recDel:"will be deleted",recDelDry:"would be deleted",recPlay:"Play",recTl:"Timelapse",tlNewer:"Newer",tlOlder:"Older",tlOf:"of",tlAll:"Show all",tlAllT:"All timelapses",tlSearch:"Search: name, date (e.g. Brick, 12/05, Saturday)",tlNone:"Nothing found.",recBackup:"Backup",recBackupFiles:"files backed up",recBackupLast:"last checked",recBackupNoTarget:"target not reachable (NAS off?) – next try",recBackupErr:"last attempt failed (see log)",recFull:"Full recordings",
  recNoTl:"No timelapses on the USB stick. When sending from Bambu Studio (icon next to “Timelapse”) or Bambu Handy, choose “External” as target – if the stick is full they go to internal storage.",last:"last",rst:"↺",rstT:"Reset: discard the stored value (e.g. after a refill with old tags)",rstQ:"Discard the stored remaining value of this spool? The printer's value applies again afterwards.",lastT:"Last known value – the AMS estimates again once the spool is used",connected:"Printer connected",unreach:"Printer not reachable",
  dry:"Dry run",noserver:"No connection to the server",unknown:"unknown",automatic:"Automation",locked:"Switch-off locked",
  starting:"Printer starting …",startingT:"The plug is on. As soon as the printer has booted (about 1–2 minutes), all values will appear here again.",
  isoff:"Off",isoffT:"The printer is switched off. Click “Switch on” above to start it.",nores:"Not reachable",noresT:"Neither printer nor plug respond.",
  states:{IDLE:"Ready",PREPARE:"Preparing",RUNNING:"Printing",PAUSE:"Paused",FINISH:"Finished",FAILED:"Failed",UNKNOWN:"Unknown"},
  lvl:{1:"Error",2:"Warning",3:"Info",4:"Info"},msgword:"Message",printerr:"Print error",lookup:"Click the code for the explanation at Bambu Lab.",
  now:"Now",clock:"",tomorrow:"tomorrow ",nl:"Left nozzle (main)",nr:"Right nozzle",nz:"Nozzle",bed:"Bed",chamber:"Chamber",printing:"printing",
  ntype:{HS:"Hardened steel",HH:"Hardened steel, high flow",SS:"Stainless steel"},
  speed:"Speed",speeds:{1:"Silent",2:"Standard",3:"Sport",4:"Ludicrous"},fans:"Fans",fpart:"Part",faux:"Aux",fch:"Chamber",
  light:"Chamber light",lon:"on",loff:"off",sd:"Storage (USB)",free:"free of",none:"none",wifi:"Wi-Fi signal",wq:["good","ok","weak"],
  ai:"AI features",sens:"sensitivity",sensv:{low:"low",medium:"medium",high:"high"},
  ain:{spaghetti_detector:"Spaghetti detection",first_layer_inspector:"First layer inspection",buildplate_marker_detector:"Build plate detection",printing_monitor:"Print monitoring",allow_skip_parts:"Skip parts"},
  rh:"% RH",empty:"empty",extshort:"external",slotw:"slot",light_t:"Light",dark_t:"Dark",refresh_t:"Refresh now",auto_t:"Automatic (follow device)",confirm:"Really switch off the printer? (only if everything is quiet)",error:"Error",
  keep:"Keep on after this print",keepOff:"Switch off automatically after all",keepT:"One time: the plug stays on after this print, e.g. when the next print follows right away."}};
// Sprache: gespeicherte Wahl, sonst Browsersprache
let lang;try{lang=localStorage.getItem("x2d_lang")}catch(e){}
if(lang!=="de"&&lang!=="en")lang=(navigator.language||"").toLowerCase().startsWith("de")?"de":"en";
let L=I[lang];
function setLang(l){lang=l;L=I[l];try{localStorage.setItem("x2d_lang",l)}catch(e){}
 document.documentElement.lang=l;$("lde").className=l==="de"?"sel":"";$("len").className=l==="en"?"sel":"";
 document.querySelectorAll("[data-t]").forEach(el=>{el.textContent=L[el.dataset.t]});$("msg").textContent="";
 [["refresh",L.refresh_t],["tauto",L.auto_t],["tlight",L.light_t],["tdark",L.dark_t]].forEach(([id,t])=>{$(id).title=t;$(id).setAttribute("aria-label",t)});load()}
$("lde").onclick=()=>setLang("de");$("len").onclick=()=>setLang("en");
// Design: auto (Gerät) | light | dark – Wahl wird im Browser gemerkt
let theme;try{theme=localStorage.getItem("x2d_theme")}catch(e){}
if(theme!=="light"&&theme!=="dark")theme="auto";
function setTheme(t){theme=t;try{localStorage.setItem("x2d_theme",t)}catch(e){}
 if(t==="auto")delete document.documentElement.dataset.theme;else document.documentElement.dataset.theme=t;
 $("tauto").className=t==="auto"?"sel":"";$("tlight").className=t==="light"?"sel":"";$("tdark").className=t==="dark"?"sel":""}
$("tauto").onclick=()=>setTheme("auto");$("tlight").onclick=()=>setTheme("light");$("tdark").onclick=()=>setTheme("dark");
const num=(v,d)=>v.toLocaleString(L.loc,{minimumFractionDigits:d,maximumFractionDigits:d});
function fmtMin(m){if(m==null)return"–";m=+m;const h=Math.floor(m/60);return h?h+" h "+(m%60)+" min":m+" min"}
async function load(){
 try{const r=await fetch("api/status?lang="+lang,{cache:"no-store"});const d=await r.json();last=d;render(d)}
 catch(e){$("sub").textContent=L.noserver}}
function render(d){
 const s=d.printer||{};
 $("sub").textContent=(d.connected?L.connected:L.unreach)+(d.dry_run?" · "+L.dry:"")+" · "+new Date().toLocaleTimeString(L.loc);
 $("plug").textContent=d.plug||L.unknown;$("plug").className="pstate "+(d.plug==="ON"?"on":"off");
 $("auto").textContent=L.automatic+": "+(d.auto||"–");
 const offR=d.off_reasons||[];
 if(!busy){$("btnOn").disabled=d.plug==="ON";$("btnOff").disabled=offR.length>0}
 $("reccard").style.display=d.recordings?"":"none";$("filcard").style.display=d.filament?"":"none";
 $("keepbox").style.display=(d.keep_possible&&d.plug==="ON")?"":"none";
 $("btnKeep").textContent=d.keep_on?L.keepOff:L.keep;$("btnKeep").className=d.keep_on?"sel":"";$("btnKeep").title=L.keepT;
 $("lock").textContent=(d.plug==="ON"&&offR.length)?L.locked+": "+offR.join("; "):"";
 if(!d.connected){
  $("live").style.display="none";$("errbox").style.display="none";$("offcard").style.display="";
  if(d.plug==="ON"){$("offtitle").textContent=L.starting;$("offtext").textContent=L.startingT}
  else if(d.plug==="OFF"){$("offtitle").textContent=L.isoff;$("offtext").textContent=L.isoffT}
  else{$("offtitle").textContent=L.nores;$("offtext").textContent=L.noresT}
  return}
 $("live").style.display="";$("offcard").style.display="none";
 $("state").textContent=L.states[s.state]||s.state;$("job").textContent=s.job&&s.job!=="-"?s.job:"";
 $("pct").textContent=(s.percent??"–")+" %";$("bar").style.width=(s.percent||0)+"%";
 $("layer").textContent=(s.layer??"–")+" / "+(s.layers??"–");$("rest").textContent=fmtMin(s.remaining);
 const active=["RUNNING","PREPARE","PAUSE"].includes(s.state);
 if(active&&s.remaining>0){const e=new Date(Date.now()+s.remaining*60000),today=new Date();
  let t=e.toLocaleTimeString(L.loc,{hour:"2-digit",minute:"2-digit"})+L.clock;
  if(e.toDateString()!==today.toDateString())t=(e.toDateString()===new Date(today.getTime()+864e5).toDateString()?L.tomorrow:e.toLocaleDateString(L.loc)+" ")+t;
  $("eta").textContent=t;$("etarow").style.display=""}else $("etarow").style.display="none";
 $("stage").textContent=(active&&s.stage_text)?(L.now+": "+s.stage_text):"";
 const errs=d.errors||[];
 const E=errs.map(e=>`<div class="e"><span class="lvl${n0(e.level)}">${esc(L.lvl[e.level]||L.msgword)}</span>${e.text?` · ${esc(e.text)}`:""} <small>(${/^https:\/\/[a-z.]*bambulab\.com\//.test(e.url||"")?`<a href="${esc(e.url)}" target="_blank" rel="noopener noreferrer">${esc(e.code)}</a>`:esc(e.code)})</small></div>`);
 const anyNoText=errs.some(e=>!e.text);
 $("errbox").style.display=E.length?"":"none";$("errbox").className="card"+(errs.some(e=>e.level<=2)?" err":"");$("errs").innerHTML=E.join("")+(anyNoText?`<div class="e"><small>${L.lookup}</small></div>`:"");
 const T=[],n=s.nozzles||[];
 const ninfo=id=>{const x=(s.nozzle_info||[]).find(z=>z.id===id);if(!x)return"";
  const typ=L.ntype[String(x.type).slice(0,2)]||x.type;return `${num(+x.diameter||0,1)} mm · ${typ}`};
 // Welches Filament steckt in welcher Düse? (X2D: Extruder 1 = links/Haupt, 0 = rechts)
 const side=id=>id===1?"L":id===0?"R":"";
 const findTray=l=>l.src==="ams"?(s.trays||[]).find(t=>t.ams===l.ams&&t.slot===l.slot):(s.ext||[]).find(t=>t.slot===l.slot);
 const fil=id=>{const l=(s.loaded||[]).find(z=>z.ext_id===id);if(!l)return"";const t=findTray(l);if(!t||!t.type)return"";
  const where=l.src==="ams"?`AMS ${l.ams+1} · ${L.slotw} ${l.slot+1}`:L.extshort;
  return `<span class="fil"><i style="background:#${col(t.color)}"></i>${esc(t.type)} · ${esc(where)}</span>`};
 if(n.length===2){T.push([L.nl,n[1],ninfo(1),active&&s.active_extruder===1,fil(1)],[L.nr,n[0],ninfo(0),active&&s.active_extruder===0,fil(0)])}
 else n.forEach(t=>T.push([L.nz,t,"",false,""]));
 T.push([L.bed,s.bed,"",false,""]);if(s.chamber!=null)T.push([L.chamber,s.chamber,"",false,""]);
 $("temps").innerHTML=T.map(([nm,v,sub,a,f])=>`<div class="t ${a?"act":""}"><small>${esc(nm)}${a?" · "+esc(L.printing):""}</small><b>${n0(v)==null?"–":Math.round(v)+" °C"}</b>${sub?`<span class="sub">${esc(sub)}</span>`:""}${f}</div>`).join("");
 const spd=L.speeds[s.speed_level];const f=s.fans||{},fp=v=>v==null?"–":v+" %";
 const gb=kb=>num(kb/1048576,1)+" GB";
 const w=parseInt(s.wifi);const wq=isNaN(w)?"":(w>=-60?L.wq[0]:w>=-70?L.wq[1]:L.wq[2]);
 const ai=s.ai||{};const sens=L.sensv[s.ai_sensitivity]||s.ai_sensitivity;
 const R=[];
 if(spd)R.push([L.speed,spd+(s.speed_pct?` (${s.speed_pct} %)`:"")]);
 R.push([L.fans,`${L.fpart} ${fp(f.part)} · ${L.faux} ${fp(f.aux)} · ${L.fch} ${fp(f.chamber)}`]);
 if(s.light)R.push([L.light,s.light==="on"?L.lon:s.light==="off"?L.loff:s.light]);
 if(s.sd_total_kb)R.push([L.sd,`${gb(s.sd_free_kb)} ${L.free} ${gb(s.sd_total_kb)}`]);else if(s.sdcard===false)R.push([L.sd,L.none]);
 if(s.wifi)R.push([L.wifi,s.wifi+(wq?` (${wq})`:"")]);
 const pills=Object.keys(L.ain).filter(k=>ai[k]!=null).map(k=>`<span class="pill ${ai[k]?"on":"off"}">${esc(L.ain[k])} ${ai[k]?L.lon:L.loff}</span>`).join("");
 $("details").innerHTML=R.map(([a,b])=>`<div class="row"><span>${esc(a)}</span><span style="text-align:right">${esc(b)}</span></div>`).join("")
  +(pills?`<div class="row" style="display:block"><span>${esc(L.ai)}${sens?` · ${esc(L.sens)} ${esc(sens)}`:""}</span><div class="pills">${pills}</div></div>`:"");
 $("amsinfo").textContent="AMS"+(s.ams_temp?` · ${s.ams_temp} °C`:"")+(s.ams_humidity?` · ${s.ams_humidity} ${L.rh}`:"")
  +(s.drying?` · ${L.drying}${s.drying.filament?" "+s.drying.filament:""}${s.drying.temp?" "+n0(s.drying.temp)+" °C":""} · ${L.left} ${fmtMin(n0(s.drying.min))}`:"");
 const tile=(t,on,badge)=>{const r=n0(t.remain);return `<div class="tray ${on?"now":""}">${badge?`<span class="badge">${esc(badge)}</span>`:""}<div class="chip" style="background:${t.type?"#"+col(t.color):"transparent"}"></div>${esc(t.type||L.empty)}<br><small>${esc(t.name)}</small>${(t.type&&r!=null&&r>=1&&r<=100)?`<div class="rem"><div style="width:${r}%"></div></div><small${t.remain_cached?` title="${esc(L.lastT)}"`:""}>${t.remain_cached?esc(L.last)+" ":""}${r}&nbsp;%</small>${t.remain_cached&&t.ams!=null?`<button class="rst" data-ams="${n0(t.ams)}" data-slot="${n0(t.slot)}" title="${esc(L.rstT)}">${esc(L.rst)}</button>`:""}`:""}${t.spool_g!=null?`<small title="${esc(L.filCalcT)}">~${n0(t.spool_g)}&nbsp;g</small>`:""}</div>`};
 // Markierung je Düse: L/R = in dieser Düse geladen, grüner Rahmen = druckt gerade (nur während eines Drucks)
 const marks=(src,ams,slot)=>{const ls=(s.loaded||[]).filter(l=>l.src===src&&l.slot===slot&&(src==="ext"||l.ams===ams));
  return {badge:ls.map(l=>side(l.ext_id)).filter(Boolean).sort().join(" "),on:active&&ls.some(l=>l.ext_id===s.active_extruder)}};
 $("trays").innerHTML=(s.trays||[]).map(t=>{const m=marks("ams",t.ams,t.slot);return tile(t,m.on,m.badge)}).join("");
 // Externe Spule: nur belegte Plätze zeigen, sonst ein "leer"
 const ext=(s.ext||[]).filter(t=>t.type);const extShow=ext.length?ext:[{slot:-1,type:"",name:"",color:""}];
 $("extbox").style.display=(s.ext||[]).length?"":"none";
 $("ext").innerHTML=extShow.map(t=>{const m=t.slot>=0?marks("ext",null,t.slot):{on:false,badge:""};return tile(t,m.on,m.badge)}).join("");}
async function sw(what){
 if(what==="off"&&!confirm(L.confirm))return;
 busy=true;$("btnOn").disabled=$("btnOff").disabled=true;$("msg").className="msg";$("msg").textContent="…";
 try{const r=await fetch("api/plug/"+what+"?lang="+lang,{method:"POST",headers:{"X-Requested-With":"x2d"}});const d=await r.json();
  $("msg").className="msg "+(d.ok?"ok":"err");$("msg").textContent=d.message}
 catch(e){$("msg").className="msg err";$("msg").textContent=L.error+": "+e}
 busy=false;load()}
$("btnOn").onclick=()=>sw("on");$("btnOff").onclick=()=>sw("off");
const mb=b=>b>=1e9?(b/1e9).toLocaleString(L.loc,{maximumFractionDigits:1})+" GB":Math.max(1,Math.round(b/1e6))+" MB",gb=mb;
const dt=(t,o)=>new Date(t*1000).toLocaleString(L.loc,o);
const isName=n=>/^[A-Za-z0-9._-]{1,160}$/.test(n||"");
let recData=null;
const P={parts:[],offs:[],total:0,idx:0,cur:0,drag:false,title:""};
const V=()=>[$("pv0"),$("pv1")];
const hms=t=>{t=Math.max(0,Math.floor(t||0));const h=Math.floor(t/3600),m=Math.floor(t%3600/60),x=t%60;return (h?h+":"+String(m).padStart(2,"0"):m)+":"+String(x).padStart(2,"0")};
function pCalc(){let o=0;P.offs=P.parts.map(p=>{const a=o;o+=p.dur;return a});P.total=o;$("pseek").max=Math.max(1,Math.round(o))}
function pShow(){const v=V()[P.cur],t=P.offs[P.idx]+(v.currentTime||0);if(!P.drag)$("pseek").value=Math.round(t);
 $("ptime").textContent=hms(P.drag?+$("pseek").value:t)+" / "+hms(P.total);$("pplay").textContent=v.paused?"▶":"❚❚";
 $("pname").textContent=P.title+(P.parts.length>1?` · ${L.recPart} ${P.idx+1}/${P.parts.length}`:"")}
function pPreload(i){const o=V()[1-P.cur];if(i<P.parts.length&&o.dataset.i!==String(i)){o.dataset.i=i;o.src=P.parts[i].src;o.load()}}
function pLoad(i,t,play){let vs=V(),v=vs[P.cur];
 if(v.dataset.i!==String(i)){if(vs[1-P.cur].dataset.i===String(i)){v.pause();P.cur=1-P.cur;v=vs[P.cur]}else{v.dataset.i=i;v.src=P.parts[i].src}}
 vs[P.cur].classList.remove("hid");vs[1-P.cur].classList.add("hid");vs[1-P.cur].pause();
 P.idx=i;v.playbackRate=+$("prate").value;
 const go=()=>{try{v.currentTime=t||0}catch(e){}if(play)v.play().catch(()=>{});pShow()};
 v.readyState>=1?go():v.addEventListener("loadedmetadata",go,{once:true});pPreload(i+1)}
function playParts(parts,title,start){V().forEach(v=>{v.pause();v.removeAttribute("src");v.dataset.i="";v.load()});
 P.parts=parts;P.title=title;P.cur=0;pCalc();$("player").style.display="flex";pLoad(start||0,0,true)}
function playGroup(gi,k){const g=recData.groups[gi];let prev=g.start;
 const parts=g.files.filter(f=>isName(f.name)).map(f=>{const d=Math.max(30,f.end-prev);prev=f.end;return {src:"api/rec/rec/"+f.name,dur:d,real:false}});
 playParts(parts,(g.job?g.job+" · ":"")+dt(g.start,{weekday:"short",day:"numeric",month:"numeric",hour:"2-digit",minute:"2-digit"}),k)}
V().forEach((v,n)=>{
 v.addEventListener("loadedmetadata",()=>{const i=+v.dataset.i,p=P.parts[i];if(p&&!p.real&&isFinite(v.duration)){p.dur=v.duration;p.real=true;pCalc();pShow()}});
 v.addEventListener("timeupdate",()=>{if(n===P.cur)pShow()});
 v.addEventListener("play",()=>{if(n===P.cur)pShow()});v.addEventListener("pause",()=>{if(n===P.cur)pShow()});
 v.addEventListener("ended",()=>{if(n===P.cur&&P.idx<P.parts.length-1)pLoad(P.idx+1,0,true)});
 v.addEventListener("click",()=>$("pplay").click())});
$("pplay").onclick=()=>{const v=V()[P.cur];v.paused?v.play().catch(()=>{}):v.pause()};
$("pseek").addEventListener("input",()=>{P.drag=true;pShow()});
$("pseek").addEventListener("change",()=>{P.drag=false;const t=+$("pseek").value;let i=P.offs.findIndex((o,k)=>t<o+P.parts[k].dur);if(i<0)i=P.parts.length-1;
 pLoad(i,t-P.offs[i],!V()[P.cur].paused||true)});
$("prate").onchange=()=>{V().forEach(v=>v.playbackRate=+$("prate").value)};
$("pfull").onclick=()=>{const b=document.querySelector(".pbox");document.fullscreenElement?document.exitFullscreen():(b.requestFullscreen&&b.requestFullscreen().catch(()=>{}))};
async function loadRecs(){const box=$("recs");box.innerHTML=`<div class="auto">${esc(L.recLoading)}</div>`;$("btnRec").textContent=L.recReload;
 let d;try{d=await (await fetch("api/rec/list")).json()}catch(e){d={ok:false,error:String(e)}}
 recData=d;if(!d.ok){box.innerHTML=`<div class="auto" style="color:var(--bad)">${esc(L.recErr)}: ${esc(d.error)}</div>`;return}
 const info=d.cleanup?(L.recKeep.replace("{n}",n0(d.keep))+(d.dry_run?" "+L.recKeepDry:"")):L.recNoClean;
 let h="";
 if(d.backup){const b=d.backup;h+=`<div class="auto"><small>${esc(L.recBackup)}: ${esc(b.dir)} · ${n0(b.files)} ${esc(L.recBackupFiles)}${b.videos?` + ${n0(b.videos)} ${esc(L.recParts)}`:""}${b.last_ok?" · "+esc(L.recBackupLast)+" "+esc(dt(b.last_ok,{hour:"2-digit",minute:"2-digit"})):""}${b.error?` · <span style="color:var(--warn)">${esc(b.error==="target"?L.recBackupNoTarget+(b.next_try?" "+dt(b.next_try,{weekday:"short",hour:"2-digit",minute:"2-digit"}):""):L.recBackupErr)}</span>`:""}</small></div>`}
 h+=`<div class="sec">${esc(L.recTl)}</div>`;
 h+=d.timelapse.length?`<div id="tlbox"></div>`:`<div class="auto"><small>${esc(L.recNoTl)}</small></div>`;
 h+=`<div class="sec" style="margin-top:16px">${esc(L.recFull)}</div><div class="auto">${esc(info)}</div>`;
 if(!d.groups.length)h+=`<div class="auto">${esc(L.recNone)}</div>`;
 d.groups.forEach((g,i)=>{const mins=Math.max(1,Math.round((g.end-g.start)/60));
  const day=dt(g.start,{weekday:"short",day:"numeric",month:"numeric"}),t1=dt(g.start,{hour:"2-digit",minute:"2-digit"}),t2=dt(g.end,{hour:"2-digit",minute:"2-digit"});
  h+=`<div class="rg" data-i="${i}">${g.thumb&&isName(g.thumb)?`<img loading="lazy" alt="" src="api/rec/thumb/${esc(g.thumb)}">`:`<div class="noimg"></div>`}
   <div>${g.job?`<b>${esc(g.job)}</b><br><small class="auto">${esc(day)} ${esc(t1)}–${esc(t2)}</small>`:`<b>${esc(day)} ${esc(t1)}–${esc(t2)}</b>`}${g.remove?`<span class="tag">${esc(d.dry_run?L.recDelDry:L.recDel)}</span>`:""}<br>
   <small class="auto">${esc(fmtMin(mins))} · ${esc(gb(g.size))} · ${n0(g.files.length)} ${esc(g.files.length===1?L.recPart:L.recParts)}</small>
   <div class="gact"><a href="#" data-all="${i}">▶ ${esc(L.recPlayAll)}</a></div></div></div>
   <div class="parts" id="parts${i}">${g.files.filter(f=>isName(f.name)).map((f,k)=>`<div><span>${esc(L.recPart)} ${k+1} · ${esc(L.recUntil)} ${esc(dt(f.end,{hour:"2-digit",minute:"2-digit"}))} · ${esc(mb(f.size))}</span>
    <span><a href="#" data-gi="${i}" data-k="${k}">▶ ${esc(L.recPlay)}</a></span></div>`).join("")}</div>`});
 box.innerHTML=h;tlPage=0;renderTl()}
const TLN=5;let tlPage=0;
function tlRow(t){const hm={hour:"2-digit",minute:"2-digit"},t0=t.start||t.end;
 const when=dt(t0,{weekday:"short",day:"numeric",month:"numeric"})+" "+dt(t0,hm)+(t.start&&t.has_end?"–"+dt(t.end,hm):"");
 return `<div class="rg tl" data-play="api/rec/tl/${esc(t.name)}" data-name="${esc(L.recTl+" · "+(t.job?t.job+" · ":"")+when)}">${t.thumb&&isName(t.thumb)?`<img loading="lazy" alt="" src="api/rec/tlthumb/${esc(t.thumb)}">`:`<div class="noimg"></div>`}
 <div>${t.job?`<b>${esc(t.job)}</b><br><small class="auto">${esc(when)}</small>`:`<b>${esc(when)}</b>`}<br><small class="auto">${esc(mb(t.size))}</small>
 <div class="gact"><a href="#">▶ ${esc(L.recPlay)}</a></div></div></div>`}
function renderTl(){const box=$("tlbox");if(!box||!recData)return;const all=recData.timelapse.filter(t=>isName(t.name)),n=all.length,pages=Math.ceil(n/TLN);
 tlPage=Math.max(0,Math.min(tlPage,pages-1));const a=tlPage*TLN,b=Math.min(n,a+TLN);
 box.innerHTML=all.slice(a,b).map(tlRow).join("")+(n>TLN?`<div class="tlnav"><button data-tl="prev" ${tlPage?"":"disabled"}>◀ ${esc(L.tlNewer)}</button>
  <span class="auto">${a+1}–${b} ${esc(L.tlOf)} ${n}</span><button data-tl="next" ${tlPage<pages-1?"":"disabled"}>${esc(L.tlOlder)} ▶</button>
  <button data-tl="all">${esc(L.tlAll)}</button></div>`:"")}
function tlText(t){const t0=t.start||t.end;return [t.job||"",t.name,dt(t0,{weekday:"long",day:"numeric",month:"long",year:"numeric"}),dt(t0,{day:"2-digit",month:"2-digit",year:"numeric"}),dt(t0,{hour:"2-digit",minute:"2-digit"})].join(" ").toLowerCase()}
function filterTl(){const all=recData.timelapse.filter(t=>isName(t.name)),words=$("tlq").value.toLowerCase().split(/\s+/).filter(Boolean);
 const hit=all.filter(t=>{const x=tlText(t);return words.every(w=>x.includes(w))});
 $("tlallList").innerHTML=hit.map(tlRow).join("")||`<div class="auto">${esc(L.tlNone)}</div>`;
 $("tlcount").textContent=words.length?`${hit.length} ${L.tlOf} ${all.length}`:`${all.length}`}
let tlqT=null;
function openTlAll(){$("tlq").value="";$("tlq").placeholder=L.tlSearch;filterTl();$("tlall").style.display="flex";setTimeout(()=>$("tlq").focus(),50)}
$("tlq").addEventListener("input",()=>{clearTimeout(tlqT);tlqT=setTimeout(filterTl,150)});
const closeTlAll=()=>{$("tlall").style.display="none";$("tlallList").innerHTML=""};
$("tlall").addEventListener("click",ev=>{if(ev.target.id==="tlall"||ev.target.id==="tlclose"){closeTlAll();return}
 const r=ev.target.closest("[data-play]");if(r){ev.preventDefault();playParts([{src:r.dataset.play,dur:60,real:false}],r.dataset.name,0)}});
$("btnRec").onclick=()=>{$("btnRecHide").style.display="";loadRecs()};
$("btnRecHide").onclick=()=>{$("recs").innerHTML="";$("btnRecHide").style.display="none";$("btnRec").textContent=L.recShow};
let filData=null,filPeriod="all";
const kg=g=>g==null?"–":(g>=1000?(g/1000).toLocaleString(L.loc,{maximumFractionDigits:2})+" kg":Math.round(g)+" g");
const len=m=>m==null?"":(m>=1000?(m/1000).toLocaleString(L.loc,{maximumFractionDigits:2})+" km":Math.round(m).toLocaleString(L.loc)+" m");
const slotLabel=k=>{if(!k)return L.filShelf;const m=/^A(\d+)-(\d+)$/.exec(k);return m?`AMS ${+m[1]+1} · ${L.slot||"Fach"} ${+m[2]+1}`:L.filExt};
const FILMODE=/\/filament\/?$/.test(location.pathname);
let filQ="",filSort="slot";
async function fetchFil(){filData=await (await fetch(`api/filament?lang=${lang}&p=${encodeURIComponent(filPeriod)}&tz=${-new Date().getTimezoneOffset()}`)).json()}
async function loadFil(){const box=$("fil");if(!filData)box.innerHTML=`<div class="auto">…</div>`;
 try{await fetchFil()}catch(e){box.innerHTML=`<div class="auto" style="color:var(--bad)">${esc(String(e))}</div>`;return}
 FILMODE?renderFil():renderFilSummary()}
const dot=c=>`<div class="chip" style="background:${c?"#"+col(c):"transparent"}"></div>`;
const lbl=(m,n)=>{m=m||"";n=n||"";return n&&n.toUpperCase().startsWith(m.toUpperCase())?n:(m+(n?" "+n:""))};
const pc=sp=>sp.remain_g!=null&&sp.weight_g?Math.round(100*sp.remain_g/sp.weight_g):null;
const amp=sp=>{const p=pc(sp);if(p==null)return"";const c=p>50?"g":p>25?"y":"r";return `<span class="amp ${c}" title="${p} %"></span>`};
const right=sp=>{if(!sp||sp.remain_g==null)return `<div class="qty"><small>–</small></div><span class="ampc"></span>`;
 const p=pc(sp),c=p==null?"":p>50?"g":p>25?"y":"r";
 return `<div class="qty" title="${p!=null?p+" %":""}"><div><b>${n0(Math.round(sp.remain_g))} g</b>${sp.weight_g?`<small> / ${n0(Math.round(sp.weight_g))} g</small>`:""}</div>
  ${p!=null?`<div class="qbar"><i class="${c}" style="width:${Math.max(2,Math.min(100,p))}%"></i></div>`:""}</div><span class="ampc">${amp(sp)}</span>`};
function renderFilSummary(){const d=filData,live=d.spools.filter(sp=>sp.status!=="empty");
 const tot=live.reduce((a,sp)=>a+(sp.remain_g||0),0),low=live.filter(sp=>pc(sp)!=null&&pc(sp)<=50).sort((a,b)=>pc(a)-pc(b));
 const worst=live.filter(sp=>pc(sp)!=null).sort((a,b)=>pc(a)-pc(b))[0];
 let h=`<div class="fl" style="border-top:0">${worst?dot(worst.color):""}<div class="grow"><b>${n0(live.length)} ${esc(L.filRolls)} · ${esc(kg(tot))}</b><br>
  <small>${worst?esc(L.filWorst)+": "+esc(lbl(worst.material,worst.name))+" · "+esc(slotLabel(worst.slot)):""}${low.length?" · "+n0(low.length)+" "+esc(L.filLow):""}</small></div>${right(worst)}</div>`;
 const S=d.summary||{},row=(t,x)=>x&&x.n?`<div class="kv"><span>${esc(t)}</span><span>${n0(x.n)} ${esc(lang==="de"?L.filPrints:L.filPrints.toLowerCase())}${x.failed?" ("+n0(x.failed)+" "+esc(L.filFail)+")":""} · ${esc(fmtMin(Math.round((x.secs||0)/60)))} · ${esc(kg(x.grams||0))}${x.meters?" · "+esc(len(x.meters)):""}</span></div>`:"";
 const mn=S.month&&S.month.k?new Date(+S.month.k.slice(0,4),+S.month.k.slice(5,7)-1,1).toLocaleDateString(L.loc,{month:"long"}):"";
 const stats=row(mn,S.month)+row(S.year&&S.year.k||"",S.year)+row(L.filAll,S.all);
 low.filter(sp=>sp!==worst).slice(0,5).forEach(sp=>{h+=`<div class="fl">${dot(sp.color)}<div class="grow"><b>${esc(lbl(sp.material,sp.name))}</b> <small>· ${esc(slotLabel(sp.slot))}</small></div>${right(sp)}</div>`});
 if(low.length>6)h+=`<div class="auto"><small>+${n0(low.length-6)}</small></div>`;
 if(stats)h+=`<div style="margin-top:8px;padding-top:6px;border-top:1px solid var(--line)">${stats}</div>`;
 $("fil").innerHTML=h}
function renderFil(){const box=$("fil"),d=filData,byId={};d.spools.forEach(sp=>byId[sp.id]=sp);

 const amt=sp=>sp.remain_g==null?"–":`~${kg(sp.remain_g)}${pc(sp)!=null?` (${pc(sp)} %)`:""}`;
 const SIZES=[250,500,750,1000];
 const sizeSel=(attr,cur)=>`<select ${attr}>${(SIZES.includes(cur)||!cur?SIZES:[...SIZES,cur].sort((a,b)=>a-b)).map(g=>`<option value="${g}" ${g===(cur||1000)?"selected":""}>${g} g</option>`).join("")}</select>`;
 let h=`<div class="sec">${esc(L.filNow)}</div>`;
 d.slots.filter(sl=>sl.ams!=null||sl.type).forEach(sl=>{const sp=sl.spool?byId[sl.spool]:null;
  h+=`<div class="fl">${dot(sl.type?sl.color:"")}<div class="grow"><b>${esc(sl.type?lbl(sl.type,sl.name):L.filSlotEmpty)}</b> <small>· ${esc(slotLabel(sl.key))}</small>
   <div class="fctl">${sl.type&&!sl.chip?`${sizeSel(`data-fsize-new="${esc(sl.key)}"`,1000)}<button data-fnew="${esc(sl.key)}">${esc(sp?L.filNewRoll2:L.filNewRoll)}</button>${sp?"":` <small>${esc(L.filNoRoll)}</small>`}`:`<small>${esc(sl.type?L.filChip:"")}</small>`}</div></div>${right(sp)}</div>`});
 const all=d.spools.filter(sp=>sp.status!=="empty"),words=filQ.toLowerCase().split(/\s+/).filter(Boolean);
 const txt=sp=>[lbl(sp.material,sp.name),sp.material,sp.color?"#"+sp.color:"",slotLabel(sp.slot),sp.chip?"":L.filNoRoll].join(" ").toLowerCase();
 const live=all.filter(sp=>words.every(w=>txt(sp).includes(w)));
 const so={slot:(a,b)=>(a.slot==null)-(b.slot==null)||String(a.slot||"").localeCompare(String(b.slot||""))||(b.last_seen-a.last_seen),
   low:(a,b)=>(pc(a)??999)-(pc(b)??999),high:(a,b)=>(pc(b)??-1)-(pc(a)??-1),name:(a,b)=>lbl(a.material,a.name).localeCompare(lbl(b.material,b.name))||String(a.color).localeCompare(String(b.color))};
 live.sort(so[filSort]||so.slot);
 h+=`<div class="sec rechead" style="margin-top:16px"><span>${esc(L.filStock)} <small class="auto">${words.length?n0(live.length)+" "+esc(L.tlOf)+" ":""}${n0(all.length)}</small></span></div>
  <div class="ftools"><input type="search" id="filq" value="${esc(filQ)}" placeholder="${esc(L.filSearch)}" autocomplete="off">
  <select id="filsort">${[["slot",L.filSortSlot],["low",L.filSortLow],["high",L.filSortHigh],["name",L.filSortName]].map(([v,t])=>`<option value="${v}" ${v===filSort?"selected":""}>${esc(t)}</option>`).join("")}</select></div>`;
 if(!live.length)h+=`<div class="auto">${esc(all.length?L.tlNone:L.filNone)}</div>`;
 live.forEach(sp=>{h+=`<div class="fl">${dot(sp.color)}<div class="grow"><b>${esc(lbl(sp.material,sp.name))}</b>${sp.chip?"":" <small>("+esc(L.filNoRoll.split(" – ")[0])+")</small>"}
   <small>· ${esc(slotLabel(sp.slot))} · ${esc(L.filSeen)} ${esc(dt(sp.last_seen,{day:"numeric",month:"numeric",year:"2-digit"}))}</small>
   <div class="fctl">${sizeSel(`data-fsize="${n0(sp.id)}" title="${esc(L.filSize)}"`,Math.round(sp.weight_g||0))}<button data-fedit="${n0(sp.id)}">${esc(L.filEdit)}</button><button data-fempty="${n0(sp.id)}">${esc(L.filEmpty)}</button></div></div>${right(sp)}</div>`});
 const gone=d.spools.filter(sp=>sp.status==="empty");
 if(gone.length){h+=`<details class="emptyl"><summary class="auto">${esc(L.filEmptyList)} (${n0(gone.length)})</summary>`+gone.map(sp=>`<div class="fl">${dot(sp.color)}<div class="grow"><b>${esc(lbl(sp.material,sp.name))}</b><br>
   <small>${esc(kg(sp.weight_g))} · ${esc(L.filUsedSp)} ${esc(kg(sp.used_g||0))}${sp.emptied?" · "+esc(L.filEmptied)+" "+esc(dt(sp.emptied,{day:"numeric",month:"numeric",year:"2-digit"})):""}</small></div>
   <button data-frestore="${n0(sp.id)}">${esc(L.filRestore)}</button></div>`).join("")+`</details>`}
 const sum={};live.forEach(sp=>{if(sp.remain_g==null)return;const k=(sp.material||"?")+"|"+(sp.color||"");(sum[k]=sum[k]||{m:sp.material,c:sp.color,g:0,n:0});sum[k].g+=sp.remain_g;sum[k].n++});
 const sums=Object.values(sum).sort((a,b)=>b.g-a.g);
 if(sums.length){h+=`<div class="sec" style="margin-top:16px">${esc(L.filSum)}</div>`;sums.forEach(x=>{h+=`<div class="fl">${dot(x.c)}<div class="grow">${esc(x.m||"?")} <small>#${esc(x.c||"")}</small></div><span>${n0(x.n)}× · ${esc(kg(x.g))}</span></div>`})}
 const mName=m=>new Date(+m.slice(0,4),+m.slice(5,7)-1,1).toLocaleDateString(L.loc,{month:"long",year:"numeric"});
 const opts=[["all",L.filAll],...d.years.map(y=>[y,y]),...d.months.map(m=>[m,mName(m)])];
 const p=d.prints||{};h+=`<div class="sec rechead" style="margin-top:16px"><span>${esc(L.filStats)}</span><select id="filper">${opts.map(([v,t])=>`<option value="${esc(v)}" ${v===d.period?"selected":""}>${esc(t)}</option>`).join("")}</select></div>
  <div class="kv"><span>${esc(L.filPrints)}</span><span>${n0(p.n||0)} (${n0(p.ok||0)} ${esc(L.filOk)}, ${n0(p.failed||0)} ${esc(L.filFail)})</span></div>
  <div class="kv"><span>${esc(L.filHours)}</span><span>${esc(fmtMin(Math.round((p.secs||0)/60)))}</span></div>
  <div class="kv"><span>${esc(L.filUsed)}</span><span>${esc(kg(p.grams||0))}${p.meters?" · "+esc(len(p.meters)):""}</span></div>`;
 const ch=[...d.chart].reverse();if(ch.length){const mx=Math.max(...ch.map(m=>m.g||0),1);
  const lab=k=>k.length===10?String(+k.slice(8)):`${k.slice(5,7)}/${k.slice(2,4)}`;
  h+=`<div class="auto" style="margin-top:10px">${esc(d.period.length===7?L.filDay:L.filMonth)}</div><div class="bars">${ch.map(m=>`<div style="height:${Math.max(2,Math.round(80*(m.g||0)/mx))}px">${ch.length<=14?`<b>${esc(kg(m.g))}</b>`:""}<span>${esc(lab(m.k))}</span></div>`).join("")}</div><div style="height:16px"></div>`}
 if(d.materials.length){h+=`<div class="auto" style="margin-top:10px">${esc(L.filByMat)}</div>`+d.materials.map(m=>`<div class="kv"><span>${esc(m.material||"?")}</span><span>${esc(kg(m.g))}${m.m?" · "+esc(len(m.m)):""}</span></div>`).join("")}
 if(d.colors.length){h+=`<div class="auto" style="margin-top:10px">${esc(L.filByCol)}</div>`+d.colors.map(c=>`<div class="fl" style="padding:4px 0">${dot(c.color)}<div class="grow">${esc(c.material||"?")} <small>#${esc(c.color||"")}</small></div><span>${esc(kg(c.g))}${c.m?" · "+esc(len(c.m)):""}</span></div>`).join("")}
 if(d.recent.length){h+=`<div class="auto" style="margin-top:10px">${esc(L.filRecent)}</div>`+d.recent.map(r=>`<div class="kv"><span>${esc(r.job||"?")} <small class="auto">${esc(dt(r.start,{day:"numeric",month:"numeric"}))}${r.result==="failed"?" · "+esc(L.filFail)+" "+n0(r.progress||0)+" %":""}</small></span><span title="${esc(r.source==="file"?L.filSrcFile:r.source==="ams"?L.filSrcAms:"")}">${r.grams!=null?esc(kg(r.grams))+(r.m?" · "+esc(len(r.m)):""):"…"}</span></div>`).join("")}
 const foc=document.activeElement&&document.activeElement.id==="filq",pos=foc?document.activeElement.selectionStart:0;
 box.innerHTML=h;if(foc){const q=$("filq");q.focus();q.setSelectionRange(pos,pos)}}
let filqT=null;
$("fil").addEventListener("input",ev=>{if(ev.target.id==="filq"){filQ=ev.target.value;clearTimeout(filqT);filqT=setTimeout(renderFil,150)}});
$("btnFil").onclick=()=>{$("btnFilHide").style.display="";loadFil()};
$("btnFilHide").onclick=()=>{$("fil").innerHTML="";$("btnFilHide").style.display="none";$("btnFil").textContent=L.recShow};
$("fil").addEventListener("change",ev=>{if(ev.target.id==="filper"){filPeriod=ev.target.value;loadFil();return}
 if(ev.target.id==="filsort"){filSort=ev.target.value;renderFil();return}
 const sel=ev.target.closest("select[data-fsize]");if(sel)filPost(`api/filament/size/${n0(sel.dataset.fsize)}?g=${n0(sel.value)}`)});
let filMsgT=null;
async function filPost(url){const m=$("filmsg");clearTimeout(filMsgT);filMsgT=setTimeout(()=>{m.className="msg";m.textContent=""},3500);try{const r=await fetch(url+(url.includes("?")?"&":"?")+"lang="+lang,{method:"POST",headers:{"X-Requested-With":"x2d"}});const d=await r.json();
  m.className="msg "+(d.ok?"ok":"err");m.textContent=d.message}catch(e){m.className="msg err";m.textContent=L.error+": "+e}loadFil()}
$("fil").addEventListener("click",ev=>{const b=ev.target.closest("button");if(!b)return;
 if(b.dataset.fnew){const sel=b.parentElement.querySelector("select");filPost(`api/filament/new/${encodeURIComponent(b.dataset.fnew)}?g=${n0(sel?sel.value:1000)}`)}
 else if(b.dataset.frestore){filPost(`api/filament/restore/${n0(b.dataset.frestore)}`)}
 else if(b.dataset.fedit){const sp=filData.spools.find(x=>x.id===+b.dataset.fedit);const g=prompt(L.filRemainQ,sp&&sp.remain_g!=null?String(Math.round(sp.remain_g)):"");if(g&&/^\d+([.,]\d+)?$/.test(g.trim()))filPost(`api/filament/remain/${n0(b.dataset.fedit)}?g=${encodeURIComponent(g.trim())}`)}
 else if(b.dataset.fempty){if(confirm(L.filEmptyQ))filPost(`api/filament/empty/${n0(b.dataset.fempty)}`)}});
$("recs").addEventListener("click",ev=>{
 const nav=ev.target.closest("button[data-tl]");if(nav){const k=nav.dataset.tl;if(k==="all")openTlAll();else{tlPage+=k==="next"?1:-1;renderTl()}return}
 const all=ev.target.closest("a[data-all]");if(all){ev.preventDefault();playGroup(+all.dataset.all,0);return}
 const part=ev.target.closest("a[data-gi]");if(part){ev.preventDefault();playGroup(+part.dataset.gi,+part.dataset.k);return}
 const a=ev.target.closest("[data-play]");if(a){ev.preventDefault();playParts([{src:a.dataset.play,dur:60,real:false}],a.dataset.name,0);return}
 if(ev.target.closest(".gact"))return;
 const g=ev.target.closest(".rg");if(g)$("parts"+g.dataset.i).classList.toggle("open")});
const closeP=()=>{if(document.fullscreenElement)document.exitFullscreen().catch(()=>{});V().forEach(v=>{v.pause();v.removeAttribute("src");v.dataset.i="";v.load()});$("player").style.display="none"};
$("pclose").onclick=closeP;$("player").addEventListener("click",ev=>{if(ev.target.id==="player")closeP()});
document.addEventListener("keydown",ev=>{if($("player").style.display==="none"){if(ev.key==="Escape"&&$("tlall").style.display!=="none")closeTlAll();return}
 if(ev.key==="Escape")closeP();else if(ev.key===" "&&ev.target.tagName!=="INPUT"&&ev.target.tagName!=="SELECT"){ev.preventDefault();$("pplay").click()}});
$("trays").addEventListener("click",async ev=>{const b=ev.target.closest("button.rst");if(!b||!confirm(L.rstQ))return;b.disabled=true;
 try{const r=await fetch(`api/remain/reset/${n0(b.dataset.ams)}/${n0(b.dataset.slot)}?lang=${lang}`,{method:"POST",headers:{"X-Requested-With":"x2d"}});const d=await r.json();
  $("msg").className="msg "+(d.ok?"ok":"err");$("msg").textContent=d.message}
 catch(e){$("msg").className="msg err";$("msg").textContent=L.error+": "+e}
 load()});
$("btnKeep").onclick=async()=>{const b=$("btnKeep");b.disabled=true;
 try{const r=await fetch("api/keep/"+(last&&last.keep_on?"off":"on")+"?lang="+lang,{method:"POST",headers:{"X-Requested-With":"x2d"}});const d=await r.json();
  $("msg").className="msg "+(d.ok?"ok":"err");$("msg").textContent=d.message}
 catch(e){$("msg").className="msg err";$("msg").textContent=L.error+": "+e}
 b.disabled=false;load()};
$("refresh").onclick=async()=>{const b=$("refresh");if(b.classList.contains("spin"))return;b.classList.add("spin");
 try{await fetch("api/refresh",{method:"POST",headers:{"X-Requested-With":"x2d"}})}catch(e){}
 await new Promise(r=>setTimeout(r,1200));await load();b.classList.remove("spin")};
setTheme(theme);setLang(lang);setInterval(load,5000);
if(FILMODE){document.body.classList.add("filmode");document.title="X2D · Filament";loadFil();setInterval(()=>{if(document.activeElement&&document.activeElement.id==="filq")return;loadFil()},60000)}
else{setTimeout(loadFil,1500);setInterval(loadFil,300000)}
</script></body></html>"""


# --------------------------------------------------------------------------
# Aufnahmen auf dem USB-Stick des Druckers (FTPS, Port 990)
# --------------------------------------------------------------------------
import ftplib      # noqa: E402
import socket      # noqa: E402
import calendar    # noqa: E402

REC_RE = re.compile(r"ipcam-record\.(\d{4})-(\d\d)-(\d\d)_(\d\d)-(\d\d)-(\d\d)\.(\d+)\.mp4")
TL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,150}\.(mp4|avi|mkv)")
MONTHS = {m: i for i, m in enumerate(["Jan", "Feb", "Mar", "Apr", "May", "Jun",
                                      "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}


class ImplicitFTPS(ftplib.FTP_TLS):
    """FTP über TLS ab dem ersten Byte (Port 990), wie Bambu-Drucker es anbieten.
    Datenkanal mit derselben TLS-Sitzung (verlangt der Drucker)."""

    def connect(self, host, port=990, timeout=20):
        self.host, self.port, self.timeout = host, port, timeout
        raw = socket.create_connection((host, port), timeout)
        self.sock = self.context.wrap_socket(raw)
        self.af = self.sock.family
        self.file = self.sock.makefile("r", encoding=self.encoding)
        self.welcome = self.getresp()
        return self.welcome

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(conn, session=self.sock.session)
        return conn, size


def parse_list_line(line, now=None):
    """Eine Zeile aus LIST (Unix-Format) -> (name, größe, mtime) oder None."""
    parts = line.split(None, 8)
    if len(parts) < 9 or parts[0].startswith("d"):
        return None
    try:
        size = int(parts[4])
        mon, day, t = MONTHS[parts[5]], int(parts[6]), parts[7]
    except (ValueError, KeyError):
        return None
    now = now or time.time()
    if ":" in t:                       # aktuelles Jahr (ältere Dateien zeigen das Jahr statt der Uhrzeit)
        hh, mm = (int(x) for x in t.split(":"))
        year = time.gmtime(now).tm_year
        ts = calendar.timegm((year, mon, day, hh, mm, 0))
        if ts > now + 86400:
            ts = calendar.timegm((year - 1, mon, day, hh, mm, 0))
    else:
        ts = calendar.timegm((int(t), mon, day, 0, 0, 0))
    return parts[8], size, ts


def group_recordings(files, thumbs=None, prints=None, gap_s=15 * 60):
    """Aufnahme-Stücke zu Drucken zusammenfassen.
    1. Wenn bekannt: über die Druckzeiten, die das Script selbst gesehen hat (prints) –
       dann steht auch der Modellname dabei.
    2. Sonst (z. B. ältere Aufnahmen): Der Drucker nimmt pro Druck durchgehend auf und teilt
       in Stücke gleicher Größe; ein neuer Druck beginnt nach einer Lücke oder nach einem
       (kürzeren) Schlussstück."""
    thumbs, prints = thumbs or {}, prints or []
    items = []
    for name, size, mtime in files:
        m = REC_RE.fullmatch(name)
        if m:
            y, mo, d, h, mi, s = (int(x) for x in m.groups()[:6])
            items.append({"name": name, "size": size, "end": mtime,
                          "stamp": calendar.timegm((y, mo, d, h, mi, s)),
                          "start": thumbs.get(name[:-4] + ".jpg")})
    items.sort(key=lambda x: (x["stamp"], x["name"]))
    now = time.time()
    for k, it in enumerate(items):
        if it["start"] is None:          # kein Vorschaubild: Ende des vorigen Stücks bzw. geschätzt
            prev_end = items[k - 1]["end"] if k else None
            it["start"] = prev_end if prev_end and it["end"] - prev_end < 1200 else it["end"] - 600
        it["pid"] = None
        for tol in (0, 180):                  # erst exakt, dann mit 3 min Spielraum (Uhren, Verzögerung)
            for n, pr in enumerate(prints):
                if pr["start"] - tol <= it["start"] <= (pr.get("end") or now) + tol:
                    it["pid"] = n
                    break
            if it["pid"] is not None:
                break
    full = max((x["size"] for x in items), default=0)
    groups, cur, prev = [], None, None
    for it in items:
        if cur is None:
            new = True
        elif it["pid"] is not None and prev["pid"] is not None:
            new = it["pid"] != prev["pid"]       # Druckzeiten bekannt -> die entscheiden
        else:
            new = it["stamp"] - prev["stamp"] > gap_s or prev["size"] < 0.9 * full
        if new:
            cur = {"files": []}
            groups.append(cur)
        cur["files"].append(it)
        prev = it
    for g in groups:
        g["size"] = sum(f["size"] for f in g["files"])
        g["end"] = max(f["end"] for f in g["files"])
        g["start"] = g["files"][0]["start"]
        g["id"] = g["files"][0]["name"]
        pids = {f["pid"] for f in g["files"]}
        g["job"] = prints[pids.pop()]["job"] if len(pids) == 1 and None not in pids else None
    return groups


TL_NAME_RE = re.compile(r"video_(\d{4})-(\d\d)-(\d\d)_(\d\d)-(\d\d)-(\d\d)")


def printer_offset(rec, thumbs):
    """Zeitzone, in der der Drucker seine Dateinamen schreibt (Stunden zu UTC). Gelernt aus den
    vollen Aufnahmen: Name = Startzeit, Vorschaubild entsteht im selben Moment."""
    offs = {}
    for n, _, _ in rec:
        m = REC_RE.fullmatch(n)
        th = thumbs.get(n[:-4] + ".jpg")
        if m and th:
            stamp = calendar.timegm(tuple(int(x) for x in m.groups()[:6]) + (0, 0, 0))
            h = round((stamp - th) / 3600)
            if -14 <= h <= 14 and abs(stamp - h * 3600 - th) < 300:
                offs[h] = offs.get(h, 0) + 1
    return max(offs, key=offs.get) if offs else None


def timelapse_items(tl, tl_thumbs, prints, groups, cache, off_h):
    """Zeitraffer mit Druckbeginn, -ende und Modellnamen.
    Im Dateinamen steht der Druckbeginn (Zeitzone des Druckers, siehe printer_offset); die
    Dateizeit ist das Ende – außer bei kopierten Dateien (dann Zeitpunkt des Kopierens)."""
    rows = []
    for n, s, t in tl:
        m = TL_NAME_RE.search(n)
        stamp = calendar.timegm(tuple(int(x) for x in m.groups()) + (0, 0, 0)) if m else None
        start = stamp - off_h * 3600 if (stamp is not None and off_h is not None) else None
        batch = sum(1 for x in tl if abs(x[2] - t) < 300) > 1          # gemeinsam kopiert
        end = t if (start is None or (not batch and 0 <= t - start <= 7 * 86400)) else None
        rows.append({"name": n, "size": s, "start": start, "end": end, "sort": start or t})
    sends = [(t, n[:-len(".gcode.3mf")]) for n, _, t in cache]
    out = []
    for r in sorted(rows, key=lambda x: -x["sort"]):
        job = None
        if r["start"] is not None:
            st = r["start"]
            cand = [(abs(st - p["start"]), p["job"]) for p in prints if p.get("job") and -30 * 60 <= st - p["start"] <= 30 * 60]
            cand = cand or [(abs(st - g["start"]), g["job"]) for g in groups if g.get("job") and abs(st - g["start"]) <= 30 * 60]
            cand = cand or [(st - t, n) for t, n in sends if 0 <= st - t <= 45 * 60]
            if cand:
                job = min(cand)[1]
        elif r["end"] is not None:
            job = timelapse_job(r["end"], prints)
        jpg = r["name"].rsplit(".", 1)[0] + ".jpg"
        out.append({"name": r["name"], "size": r["size"], "start": r["start"], "end": r["end"] or r["sort"],
                    "has_end": r["end"] is not None, "job": job, "thumb": jpg if jpg in tl_thumbs else None})
    return out


def timelapse_job(t, prints):
    """Zeitraffer entsteht am Druckende -> zum Druck, der kurz davor (bis 20 min) geendet hat."""
    best = None
    for pr in prints:
        end = pr.get("end")
        if end is not None and pr["start"] <= t and -5 * 60 <= t - end <= 20 * 60:
            if best is None or end > best["end"]:
                best = pr
    return best["job"] if best else None


class PrintHistory:
    """Merkt sich, wann welcher Druck lief (aus den MQTT-Daten) – damit lassen sich die
    Kamera-Aufnahmen sicher den Drucken zuordnen und mit dem Modellnamen anzeigen."""
    MAX = 100

    def __init__(self, directory):
        self.path = Path(directory) / "prints.json" if directory else None
        self.items = []
        self._saved = 0.0
        if self.path and self.path.exists():
            try:
                self.items = [x for x in json.loads(self.path.read_text(encoding="utf-8"))
                              if isinstance(x, dict) and isinstance(x.get("start"), (int, float))]
            except Exception as e:
                log(f"[Druckverlauf] Datei unlesbar ({e}) – fange neu an.")

    def update(self, s, now=None):
        now = now or time.time()
        last = self.items[-1] if self.items else None
        open_ = last is not None and last.get("end") is None
        if s["state"] in AutoOff.ACTIVE:
            tid = str(s.get("task_id") or "")
            if open_ and (last.get("task_id") == tid or not tid or not last.get("task_id")):
                last["seen"] = now
                if tid and not last.get("task_id"):
                    last["task_id"] = tid
                if s.get("job") and s["job"] != "-":
                    last["job"] = s["job"]
                if now - self._saved > 300:
                    self._save(now)
                return
            if open_:
                last["end"] = last.get("seen", now)
            self.items.append({"task_id": tid, "job": s.get("job") or "", "start": now, "seen": now, "end": None})
            self.items = self.items[-self.MAX:]
            self._save(now)
        elif open_ and s["state"] != "UNKNOWN":
            last["end"] = now
            self._save(now)

    def prints(self):
        """Für die Zuordnung: offener Druck, dessen letztes Lebenszeichen alt ist (Absturz,
        Strom weg), endet beim letzten Lebenszeichen."""
        now = time.time()
        out = []
        for x in self.items:
            end = x.get("end")
            if end is None and now - x.get("seen", 0) > 900:
                end = x.get("seen")
            out.append({"job": x.get("job") or "", "start": x["start"], "end": end})
        return out

    def _save(self, now):
        self._saved = now
        if not self.path:
            return
        try:
            tmp = self.path.with_suffix(".ptmp")
            tmp.write_text(json.dumps(self.items), encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception as e:
            log(f"[Druckverlauf] Konnte nicht speichern: {e}")


class Recordings:
    """Liest die Aufnahmen vom USB-Stick, liefert sie ans Webinterface und räumt auf:
    nur die vollen Aufnahmen der letzten N Drucke bleiben. Zeitraffer werden nie gelöscht."""
    CACHE_S = 30

    def __init__(self, ip, code, fingerprint, keep, cleanup, dry_run, notify=None, lang="de", history=None):
        self.ip, self.code = ip, code
        self.history = history
        self.fingerprint = (fingerprint or "").replace(":", "").strip().lower() or None
        self.keep = max(1, keep)
        self.cleanup, self.dry_run = cleanup, dry_run
        self.notify, self.lang = notify or NoNotify(), lang
        self.sem = threading.BoundedSemaphore(2)     # nicht mehr als 2 Verbindungen gleichzeitig
        self.lock = threading.Lock()
        self._cache = (0.0, None)
        self._last_plan = None
        self._fp_warned = False
        self.error = None
        self.busy = False                             # True, solange gelöscht wird
        self.backup = None

    # ---- Verbindung -------------------------------------------------------
    def _connect(self):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE      # selbstsigniert -> stattdessen Fingerabdruck prüfen
        ftp = ImplicitFTPS(context=ctx)
        ftp.connect(self.ip, 990, timeout=20)
        fp = hashlib.sha256(ftp.sock.getpeercert(binary_form=True)).hexdigest()
        if self.fingerprint and fp != self.fingerprint:
            ftp.close()
            if not self._fp_warned:
                self._fp_warned = True
                log(f"[Aufnahmen] Zertifikat des Speicherzugangs ({fp}) passt nicht zum Fingerabdruck – "
                    "kein Zugriff. Ist es wirklich der Drucker, den Wert als tls_fingerprint unter [recordings] eintragen.")
            raise ConnectionError("certificate mismatch")
        ftp.login("bblp", self.code)
        ftp.prot_p()
        return ftp

    def _list(self, ftp, path):
        lines = []
        ftp.retrlines(f"LIST {path}", lines.append)
        return [x for x in (parse_list_line(line) for line in lines) if x]

    # ---- Übersicht --------------------------------------------------------
    def overview(self, force=False):
        with self.lock:
            ts, data = self._cache
            if data is not None and not force and time.time() - ts < self.CACHE_S:
                return data
            with self.sem:
                try:
                    ftp = self._connect()
                    try:
                        rec = self._list(ftp, "/ipcam/")
                        thumbs = {n: t for n, _, t in self._list(ftp, "/ipcam/thumbnail/")}
                        tl = [x for x in self._list(ftp, "/timelapse/") if TL_RE.fullmatch(x[0])]
                        try:
                            tl_thumbs = {n for n, _, _ in self._list(ftp, "/timelapse/thumbnail/")}
                        except ftplib.all_errors:
                            tl_thumbs = set()
                        try:     # Druckdateien: Zeitpunkt des Sendens = Druckstart -> Name als Rückfall
                            cache = [x for x in self._list(ftp, "/cache/") if x[0].endswith(".gcode.3mf")]
                        except ftplib.all_errors:
                            cache = []
                        sent = [(n[:-len(".gcode.3mf")], t) for n, _, t in cache + self._sent_before()]
                    finally:
                        try:
                            ftp.quit()
                        except Exception:
                            ftp.close()
                    self.error = None
                except Exception as e:
                    self.error = f"{type(e).__name__}: {e}".replace(self.code, "***")
                    log(f"[Aufnahmen] Speicher nicht lesbar: {self.error}")
                    return None
            prints = self.history.prints() if self.history else []
            groups = group_recordings(rec, thumbs, prints)
            for g in groups:
                if not g["job"]:
                    near = [(abs(g["start"] - t), n) for n, t in sent if -2 * 60 <= g["start"] - t <= 20 * 60]
                    if near:
                        g["job"] = min(near)[1]
            for g in groups:
                first = g["files"][0]["name"][:-4] + ".jpg"
                last = g["files"][-1]["name"][:-4] + ".jpg"
                g["thumb"] = last if last in thumbs else (first if first in thumbs else None)
            data = {"groups": groups,
                    "timelapse": timelapse_items(tl, tl_thumbs, prints, groups, cache + self._sent_before(),
                                                 printer_offset(rec, thumbs)),
                    "tl_thumbs": tl_thumbs,
                    "cache": cache,
                    "thumbs": set(thumbs)}
            self._cache = (time.time(), data)
            return data

    def _sent_before(self):
        """Druckdateien, die das Backup schon gesichert hat – der Drucker löscht alte aus /cache,
        die Namen und Sendezeiten bleiben so für die Zuordnung erhalten."""
        out = list(self.backup.known_sends) if self.backup else []
        for k in (self.backup.done if self.backup else {}):
            if k.startswith("gc:"):
                try:
                    name, size, mtime = k[3:].rsplit(":", 2)
                    out.append((name, int(float(size)), int(float(mtime))))
                except ValueError:
                    pass
        return out

    def plan(self, data):
        """Welche Drucke fallen beim Aufräumen weg? Nie der neueste, nie ein laufender."""
        groups = data["groups"]
        if len(groups) <= self.keep:
            return []
        return groups[:-self.keep]

    def public(self, lang="de"):
        data = self.overview()
        if data is None:
            return {"ok": False, "error": self.error or "?"}
        gone = {g["id"] for g in self.plan(data)} if self.cleanup else set()
        return {"ok": True, "keep": self.keep, "cleanup": self.cleanup, "dry_run": self.dry_run,
                "backup": self.backup.status() if self.backup else None,
                "groups": [{"id": g["id"], "start": g["start"], "end": g["end"], "size": g["size"], "job": g["job"],
                            "thumb": g["thumb"], "remove": g["id"] in gone,
                            "files": [{"name": f["name"], "size": f["size"], "end": f["end"]} for f in g["files"]]}
                           for g in reversed(data["groups"])],
                "timelapse": data["timelapse"]}

    # ---- Aufräumen --------------------------------------------------------
    def maybe_cleanup(self, printer_state):
        """Vom Hauptprogramm alle 2 Minuten aufgerufen – auch während eines Drucks.
        Gelöscht werden nur Drucke, die nicht die neuesten sind und deren letzte Aufnahme
        mindestens 15 Minuten zurückliegt; die laufende Aufnahme bleibt immer unberührt."""
        if not self.cleanup:
            return
        data = self.overview(force=True)
        if data is None:
            return
        victims = self.plan(data)
        if not victims:
            self._last_plan = None
            return
        victims = [g for g in victims if time.time() - g["end"] > 15 * 60]
        if self.backup is not None and self.backup.videos:
            waiting = [g for g in victims if self.backup.pending(g)]
            if waiting and self._last_plan != ("wait", len(waiting)):
                self._last_plan = ("wait", len(waiting))
                log(f"[Aufnahmen] {len(waiting)} Druck(e) noch nicht gesichert – Löschen wartet aufs Backup.")
            victims = [g for g in victims if not self.backup.pending(g)]
        if not victims:
            return                                    # zu frisch – lieber später
        names = [f["name"] for g in victims for f in g["files"]]
        size = sum(g["size"] for g in victims)
        summary = (f"{len(names)} Aufnahme-Stücke aus {len(victims)} Druck(en), "
                   f"{size / 1e9:.1f} GB (behalte die letzten {self.keep} Drucke)")
        if self.dry_run:
            key = tuple(names)
            if key != self._last_plan:
                self._last_plan = key
                log(f"[Aufnahmen] TESTMODUS – würde löschen: {summary}")
                for g in victims:
                    log(f"[Aufnahmen]   Druck {time.strftime('%d.%m. %H:%M', time.gmtime(g['start']))}–"
                        f"{time.strftime('%H:%M', time.gmtime(g['end']))} UTC: "
                        f"{g['files'][0]['name']} … {g['files'][-1]['name']} ({len(g['files'])} Stücke)")
            return
        self.busy = True
        try:
            deleted, freed = self._delete(victims, data["thumbs"])
        finally:
            self.busy = False
        self._cache = (0.0, None)
        if deleted:
            log(f"[Aufnahmen] Aufgeräumt: {deleted} Stücke gelöscht, {freed / 1e9:.1f} GB frei geworden.")
            self.notify.send(tr("po_rec_t", self.lang),
                             tr("po_rec", self.lang, n=deleted, gb=f"{freed / 1e9:.1f}", keep=self.keep),
                             "prio_cleanup")

    def _delete(self, victims, thumbs):
        deleted = freed = 0
        with self.sem:
            ftp = self._connect()
            try:
                for g in victims:
                    for f in g["files"]:
                        if not REC_RE.fullmatch(f["name"]):          # doppelte Sicherheit
                            continue
                        try:
                            ftp.delete(f"/ipcam/{f['name']}")
                            deleted += 1
                            freed += f["size"]
                        except ftplib.all_errors as e:
                            log(f"[Aufnahmen] {f['name']} nicht gelöscht: {e}")
                            continue
                        jpg = f["name"][:-4] + ".jpg"
                        if jpg in thumbs:
                            try:
                                ftp.delete(f"/ipcam/thumbnail/{jpg}")
                            except ftplib.all_errors:
                                pass
            finally:
                try:
                    ftp.quit()
                except Exception:
                    ftp.close()
        return deleted, freed

    # ---- Dateien ausliefern -----------------------------------------------
    def resolve(self, kind, name):
        """Nur Dateien, die wirklich in der Übersicht stehen – kein freier Pfad von außen."""
        data = self.overview()
        if data is None:
            return None
        if kind == "rec" and REC_RE.fullmatch(name):
            for g in data["groups"]:
                for f in g["files"]:
                    if f["name"] == name:
                        return f"/ipcam/{name}", f["size"]
        elif kind == "thumb" and name in data["thumbs"]:
            return f"/ipcam/thumbnail/{name}", None
        elif kind == "tlthumb" and name in data["tl_thumbs"]:
            return f"/timelapse/thumbnail/{name}", None
        elif kind == "tl":
            for t in data["timelapse"]:
                if t["name"] == name:
                    return f"/timelapse/{name}", t["size"]
        return None

    def stream(self, path, start, length, write):
        """Ausschnitt einer Datei vom Drucker lesen und weitergeben (für Abspielen mit Spulen)."""
        with self.sem:
            ftp = self._connect()
            try:
                ftp.voidcmd("TYPE I")
                conn = ftp.transfercmd(f"RETR {path}", rest=start or None)
                left = length
                try:
                    while left is None or left > 0:
                        buf = conn.recv(65536 if left is None else min(65536, left))
                        if not buf:
                            break
                        write(buf)
                        if left is not None:
                            left -= len(buf)
                finally:
                    conn.close()
            finally:
                ftp.close()        # Übertragung evtl. abgebrochen -> Verbindung einfach schließen

    def fetch_to(self, path, target):
        """Datei vom Drucker in eine lokale Datei schreiben (für das Backup)."""
        with open(target, "wb") as fh:
            self.stream(path, 0, None, fh.write)

    def read_small(self, path, limit=2_000_000):
        out = bytearray()

        def w(b):
            out.extend(b)
            if len(out) > limit:
                raise ValueError("too large")
        self.stream(path, 0, None, w)
        return bytes(out)



class Backup:
    """Sichert Zeitraffer (mit Vorschaubild) und Druckdateien vom USB-Stick zusätzlich in einen
    Ordner, z. B. auf einem NAS. Dort wird nie etwas gelöscht. Geschrieben wird nur, wenn der
    Ordner wirklich auf einem eingehängten Netzlaufwerk liegt – fehlt das NAS, wartet das Backup,
    statt unbemerkt die eigene Platte vollzuschreiben."""
    BAD = re.compile(r'[\\/:*?"<>|\x00-\x1f]')

    def __init__(self, rec, directory, timelapse=True, printfiles=True, videos=False, tz="UTC", state_dir=None):
        self.rec = rec
        self.dir = Path(directory)
        self.timelapse, self.printfiles, self.videos = timelapse, printfiles, videos
        try:
            from zoneinfo import ZoneInfo
            self.tz = ZoneInfo(tz)
        except Exception:
            from datetime import timezone
            self.tz = timezone.utc
            log(f"[Backup] Zeitzone '{tz}' unbekannt – nehme UTC.")
        self.state = Path(state_dir) / "backup.json" if state_dir else None
        self.done = {}
        if self.state and self.state.exists():
            try:
                self.done = json.loads(self.state.read_text(encoding="utf-8"))
            except Exception:
                self.done = {}
        self.last_ok = None
        self.last_error = None
        self._warned = False
        self.next_try = 0.0
        self.offline_since = None
        self._probe = None
        self.known_sends = []          # (Name, Größe, Sendezeit) aus dem Ordner Druckdateien auf dem Ziel
        self.fdb = None                # Filament-Datenbank: einmal am Tag mitsichern
        self._db_saved = 0.0

    def probe(self, timeout=60):
        """Ziel prüfen – mit Zeitlimit, denn ein ausgeschaltetes NAS kann den Zugriff
        (Automount, NFS) lange blockieren. Ein noch hängender Test wird nicht wiederholt."""
        if self._probe is not None and self._probe.is_alive():
            self.last_error = "target"
            return False
        res = {}
        self._probe = threading.Thread(target=lambda: res.setdefault("ok", self._target_ok()), daemon=True)
        self._probe.start()
        self._probe.join(timeout)
        ok = bool(res.get("ok"))
        if not ok:
            self.last_error = "target"
        return ok

    def _stamp(self, t):
        from datetime import datetime
        return datetime.fromtimestamp(t, self.tz).strftime("%Y-%m-%d_%H-%M")

    def _clean(self, name):
        return self.BAD.sub("_", name).strip(" .")[:150] or "Druck"

    def _target_ok(self):
        """Ziel vorhanden und auf einem anderen Dateisystem als / (also wirklich das NAS)?"""
        try:
            if not self.dir.is_dir():
                return False
            return os.stat(self.dir).st_dev != os.stat("/").st_dev
        except OSError:
            return False

    def pending(self, group):
        """Sind noch Teile dieses Drucks nicht gesichert? (Dann darf das Aufräumen nicht löschen.)"""
        return self.videos and any(f"rec:{f['name']}:{f['size']}" not in self.done for f in group["files"])

    def _copy(self, src, sub, name, key):
        folder = self.dir / sub
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / name
        if target.exists():
            self.done[key] = str(target)
            return False
        part = folder / (name + ".part")
        try:
            self.rec.fetch_to(src, part)
            os.replace(part, target)
        finally:
            if part.exists():
                part.unlink()
        self.done[key] = str(target)
        log(f"[Backup] gesichert: {sub}/{name}")
        return True

    def run(self):
        if not self._target_ok():
            if not self._warned:
                self._warned = True
                log(f"[Backup] Ziel {self.dir} nicht erreichbar oder kein eingehängtes Laufwerk – Backup wartet.")
            self.last_error = "target"
            return
        self._warned = False
        self._scan_printfiles()            # vorher: Namen gesicherter Druckdateien für die Zuordnung
        data = self.rec.overview(force=True)
        if data is None:
            return
        now, n = time.time(), 0
        try:
            if self.timelapse:
                for t in data["timelapse"]:
                    key = f"tl:{t['name']}:{t['size']}"
                    if key in self.done or now - t["end"] < 120:
                        continue
                    base = f"{self._stamp(t.get('start') or t['end'])}_{self._clean(t.get('job') or t['name'].rsplit('.', 1)[0])}"
                    n += self._copy(f"/timelapse/{t['name']}", "Zeitraffer", base + "." + t["name"].rsplit(".", 1)[1], key)
                    jpg = t["name"].rsplit(".", 1)[0] + ".jpg"
                    if jpg in data["tl_thumbs"]:
                        self._copy(f"/timelapse/thumbnail/{jpg}", "Zeitraffer", base + ".jpg", "th:" + key)
            if self.videos:
                for g in data["groups"]:
                    if now - g["end"] < 15 * 60:
                        continue                      # läuft vermutlich noch
                    folder = f"Videos/{self._stamp(g['start'])}_{self._clean(g.get('job') or 'Druck')}"
                    for f in g["files"]:
                        key = f"rec:{f['name']}:{f['size']}"
                        if key not in self.done:
                            n += self._copy(f"/ipcam/{f['name']}", folder, f["name"], key)
            if self.printfiles:
                for name, size, mtime in data["cache"]:
                    key = f"gc:{name}:{size}:{mtime}"
                    if key in self.done or now - mtime < 120:
                        continue
                    n += self._copy(f"/cache/{name}", "Druckdateien",
                                    f"{self._stamp(mtime)}_{self._clean(name[:-len('.gcode.3mf')])}.gcode.3mf", key)
            if self.fdb is not None and now - self._db_saved > 86400:
                folder = self.dir / "Datenbank"
                folder.mkdir(exist_ok=True)
                part = folder / "filament.db.part"
                self.fdb.backup_to(part)
                os.replace(part, folder / "filament.db")
                self._db_saved = now
                log("[Backup] gesichert: Datenbank/filament.db")
            self.last_ok, self.last_error = time.time(), None
        except Exception as e:
            self.last_error = type(e).__name__
            log(f"[Backup] fehlgeschlagen: {type(e).__name__}: {e}".replace(self.rec.code, "***"))
        finally:
            if n or self.done:
                self._save()

    def _scan_printfiles(self):
        """Gesicherte Druckdateien einlesen (Name + Sendezeit aus dem Dateinamen) – so bleiben
        Modellnamen für alte Zeitraffer erhalten, auch wenn der Drucker die Datei längst gelöscht hat.
        Läuft im Backup-Faden, nie im Webinterface (ein schlafendes NAS könnte blockieren)."""
        from datetime import datetime
        out = []
        try:
            for f in (self.dir / "Druckdateien").iterdir():
                m = re.match(r"(\d{4}-\d\d-\d\d_\d\d-\d\d)_(.+)\.gcode\.3mf$", f.name)
                if m:
                    t = datetime.strptime(m.group(1), "%Y-%m-%d_%H-%M").replace(tzinfo=self.tz).timestamp()
                    out.append((m.group(2) + ".gcode.3mf", 0, int(t)))
        except OSError:
            return
        self.known_sends = out

    def status(self):
        return {"dir": str(self.dir), "next_try": self.next_try if self.offline_since else None, "files": sum(1 for k in self.done if not k.startswith(("th:", "rec:"))),
                "videos": sum(1 for k in self.done if k.startswith("rec:")),
                "last_ok": self.last_ok, "error": self.last_error}

    def _save(self):
        if not self.state:
            return
        try:
            tmp = self.state.with_suffix(".btmp")
            tmp.write_text(json.dumps(self.done), encoding="utf-8")
            os.replace(tmp, self.state)
        except Exception as e:
            log(f"[Backup] Merkliste nicht gespeichert: {e}")


# --------------------------------------------------------------------------
# Filament-Datenbank (SQLite): Bestand, Verbrauch pro Druck, Statistik
# --------------------------------------------------------------------------
import sqlite3     # noqa: E402
import zipfile     # noqa: E402
import io          # noqa: E402
import xml.etree.ElementTree as ET   # noqa: E402

SLOT_RE = re.compile(r"(A\d{1,2}-\d{1,2}|E\d{1,3})")


def slot_key(t):
    return f"A{t['ams']}-{t['slot']}" if "ams" in t else f"E{t['slot']}"


def chip_id(uuid):
    u = str(uuid or "").upper()
    return u if re.fullmatch(r"[0-9A-F]{16,64}", u) and u.strip("0") else None


DENSITY = {"PLA": 1.24, "PETG": 1.27, "PET": 1.27, "ABS": 1.04, "ASA": 1.07, "TPU": 1.21, "PA": 1.14,
           "PAHT": 1.14, "PC": 1.20, "PVA": 1.23, "HIPS": 1.04, "PPS": 1.35}


def grams_to_m(grams, material):
    """Länge aus Gewicht bei 1,75 mm Filament (Querschnitt 2,405 mm² -> 2,405 cm³ pro Meter)."""
    m = str(material or "").upper()
    d = next((v for k, v in sorted(DENSITY.items(), key=lambda x: -len(x[0])) if m.startswith(k)), 1.24)
    return grams / (2.405 * d) if grams else 0.0


def parse_slice_info(data):
    """Aus einer .gcode.3mf: [{type, color, idx, grams}] laut Bambu Studio."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        root = ET.fromstring(z.read("Metadata/slice_info.config"))
    out = []
    for f in root.iter("filament"):
        try:
            g = float(f.get("used_g") or 0)
        except ValueError:
            continue
        if g > 0:
            try:
                m = float(f.get("used_m") or 0) or None
            except ValueError:
                m = None
            out.append({"type": (f.get("type") or "").upper(), "color": (f.get("color") or "").lstrip("#").upper()[:6],
                        "idx": f.get("tray_info_idx") or "", "grams": g, "meters": m})
    return out


class FilamentDB:
    """Merkt sich jede Spule, die der Drucker je gesehen hat, und den Verbrauch pro Druck.
    - Bambu-Spulen mit Chip: automatisch (Kennung, Material, Farbe, Gewicht, Rest vom AMS).
    - Spulen ohne Chip: über "Neue Rolle eintragen" im Webinterface, danach wird mitgerechnet.
    - Verbrauch: aus der Druckdatei (Gramm laut Bambu Studio), bei Abbruch anteilig;
      ohne Druckdatei aus dem Rückgang des AMS-Rests (nur Chip-Spulen)."""

    def __init__(self, path, rec=None):
        self.path = str(path) if path else ":memory:"
        self.rec = rec
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        with self.lock, self.db:
            self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS spools(
              id INTEGER PRIMARY KEY, uuid TEXT UNIQUE, chip INTEGER, material TEXT, name TEXT, color TEXT,
              code TEXT, idx TEXT, weight_g REAL, remain_g REAL, remain_pct INTEGER, used_g REAL DEFAULT 0,
              slot TEXT, status TEXT, first_seen REAL, last_seen REAL);
            CREATE TABLE IF NOT EXISTS prints(
              id INTEGER PRIMARY KEY, task_id TEXT, job TEXT, start REAL, end REAL, result TEXT,
              progress INTEGER, grams REAL, source TEXT, slots TEXT, start_pct TEXT);
            CREATE TABLE IF NOT EXISTS usage(
              id INTEGER PRIMARY KEY, print_id INTEGER, spool_id INTEGER, material TEXT, color TEXT,
              grams REAL, ts REAL);
            """)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(prints)")}
        with self.db:
            if "plan" not in cols:        # Gramm laut Druckdatei, beim Start gelesen
                self.db.execute("ALTER TABLE prints ADD COLUMN plan TEXT")
            if "start_g" not in cols:     # Rest (g) der Chip-Spulen bei Druckbeginn
                self.db.execute("ALTER TABLE prints ADD COLUMN start_g TEXT")
            scols = {r[1] for r in self.db.execute("PRAGMA table_info(spools)")}
            if "size_set" not in scols:   # Rollengröße von Hand gesetzt -> Chip-Wert nicht übernehmen
                self.db.execute("ALTER TABLE spools ADD COLUMN size_set INTEGER DEFAULT 0")
            if "emptied" not in scols:
                self.db.execute("ALTER TABLE spools ADD COLUMN emptied REAL")
            ucols = {r[1] for r in self.db.execute("PRAGMA table_info(usage)")}
            if "meters" not in ucols:     # Länge in Metern (aus der Druckdatei, sonst aus dem Gewicht)
                self.db.execute("ALTER TABLE usage ADD COLUMN meters REAL")
            for r in self.db.execute("SELECT id, grams, material FROM usage WHERE meters IS NULL").fetchall():
                self.db.execute("UPDATE usage SET meters=? WHERE id=?", (round(grams_to_m(r[1], r[2]), 2), r[0]))
        self._seen = {}          # Schreibbremse: letzter Stand je Spule
        self.open_print = None   # (id, task_id) des laufenden Drucks
        row = self.db.execute("SELECT id, task_id FROM prints WHERE end IS NULL ORDER BY id DESC LIMIT 1").fetchone()
        if row:
            self.open_print = (row["id"], row["task_id"])

    # ---- laufend aus den Druckerdaten --------------------------------------
    def update(self, s, now=None):
        now = now or time.time()
        with self.lock:
            try:
                with self.db:
                    self._update_spools(s, now)
                    self._update_print(s, now)
            except sqlite3.Error as e:
                log(f"[Filament] Datenbankfehler: {e}")

    def _update_spools(self, s, now):
        for t in s.get("trays") or []:
            key = slot_key(t)
            cid = chip_id(t.get("uuid"))
            if cid:
                pct = t.get("remain") if isinstance(t.get("remain"), int) and 1 <= t["remain"] <= 100 else None
                weight = to_float(t.get("weight")) or None
                state = (key, pct, t.get("type"), t.get("color"))
                if self._seen.get(cid) == state and now - self._seen.get(cid + ":ts", 0) < 3600:
                    continue
                self._seen[cid], self._seen[cid + ":ts"] = state, now
                row = self.db.execute("SELECT * FROM spools WHERE uuid=?", (cid,)).fetchone()
                self.db.execute("UPDATE spools SET slot=NULL, status='stored' WHERE slot=? AND (uuid IS NULL OR uuid<>?) "
                                "AND status='active'", (key, cid))
                if row is None:
                    rg = pct * weight / 100 if (pct and weight) else None
                    self.db.execute("INSERT INTO spools(uuid,chip,material,name,color,code,idx,weight_g,remain_g,remain_pct,"
                                    "slot,status,first_seen,last_seen) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                    (cid, 1, t.get("type"), t.get("name"), t.get("color"), t.get("code"), t.get("idx"),
                                     weight, rg, pct, key, "active", now, now))
                else:
                    rg = row["remain_g"]
                    if row["status"] == "empty":   # als leer ausgetragen bleibt leer
                        if now - (row["last_seen"] or 0) > 3600:
                            self.db.execute("UPDATE spools SET last_seen=? WHERE id=?", (now, row["id"]))
                        continue
                    w = row["weight_g"] if row["size_set"] else (weight or row["weight_g"])
                    # AMS hat gemessen und meldet weniger als unsere Rechnung -> AMS glauben
                    if pct and w and (rg is None or pct * w / 100 < rg - 0.02 * w):
                        rg = pct * w / 100
                    self.db.execute("UPDATE spools SET material=?,name=?,color=?,code=COALESCE(?,code),idx=?,weight_g=?,"
                                    "remain_g=?,remain_pct=COALESCE(?,remain_pct),slot=?,status='active',last_seen=? WHERE id=?",
                                    (t.get("type"), t.get("name"), t.get("color"), t.get("code"), t.get("idx"), w, rg, pct,
                                     key, now, row["id"]))
            else:
                self._check_manual(key, t, now)
        for e in s.get("ext") or []:
            self._check_manual(slot_key(e), e, now)

    def _check_manual(self, key, t, now):
        """Spule ohne Chip im Fach: passt die eingetragene Rolle noch zu Material/Farbe?"""
        row = self.db.execute("SELECT * FROM spools WHERE slot=? AND status='active'", (key,)).fetchone()
        if row is None:
            return
        if row["chip"]:                     # Chip-Spule ist nicht mehr da -> ins Regal
            if not chip_id(t.get("uuid")):
                self.db.execute("UPDATE spools SET slot=NULL, status='stored' WHERE id=?", (row["id"],))
            return
        same = (str(row["material"] or "").upper() == str(t.get("type") or "").upper()
                and str(row["color"] or "").upper()[:6] == str(t.get("color") or "").upper()[:6])
        if not same:
            self.db.execute("UPDATE spools SET slot=NULL, status='stored' WHERE id=?", (row["id"],))
            log(f"[Filament] Fach {key}: anderes Filament eingelegt – Rolle #{row['id']} ins Regal gebucht.")
        elif now - (row["last_seen"] or 0) > 3600:
            self.db.execute("UPDATE spools SET last_seen=? WHERE id=?", (now, row["id"]))

    def _update_print(self, s, now):
        st = s.get("state")
        tid = str(s.get("task_id") or "")
        if st in AutoOff.ACTIVE:
            if self.open_print and (not tid or self.open_print[1] in ("", tid)):
                pid = self.open_print[0]
                if tid and not self.open_print[1]:
                    self.db.execute("UPDATE prints SET task_id=? WHERE id=?", (tid, pid))
                    self.open_print = (pid, tid)
            else:
                if self.open_print:
                    self._close(self.open_print[0], now, "unknown", None)
                pct = {chip_id(t.get("uuid")): t.get("remain") for t in s.get("trays") or []
                       if chip_id(t.get("uuid")) and isinstance(t.get("remain"), int) and t["remain"] >= 1}
                sg = {r["uuid"]: r["remain_g"] for r in self.db.execute(
                    "SELECT uuid, remain_g FROM spools WHERE chip=1 AND remain_g IS NOT NULL")}
                cur = self.db.execute("INSERT INTO prints(task_id,job,start,slots,start_pct,start_g) VALUES(?,?,?,?,?,?)",
                                      (tid, s.get("job") or "", now, "[]", json.dumps(pct), json.dumps(sg)))
                self.open_print = (cur.lastrowid, tid)
                threading.Thread(target=self._read_plan, args=(cur.lastrowid,), daemon=True).start()
            pid = self.open_print[0]
            if s.get("job") and s["job"] != "-":
                self.db.execute("UPDATE prints SET job=? WHERE id=? AND (job IS NULL OR job='' OR job='-')", (s["job"], pid))
            used = {(f"A{x['ams']}-{x['slot']}" if x.get("src") == "ams" else f"E{x['slot']}") for x in s.get("loaded") or []}
            if used:
                row = self.db.execute("SELECT slots FROM prints WHERE id=?", (pid,)).fetchone()
                old = set(json.loads(row["slots"] or "[]"))
                if not used <= old:
                    self.db.execute("UPDATE prints SET slots=? WHERE id=?", (json.dumps(sorted(old | used)), pid))
            self._progress = s.get("percent")
        elif self.open_print and st not in ("UNKNOWN", None):
            result = "finish" if st == "FINISH" else "failed" if st == "FAILED" else "unknown"
            prog = 100 if result == "finish" else to_int(s.get("percent"), None)
            if prog is None:
                prog = to_int(getattr(self, "_progress", None), None)
            pid = self.open_print[0]
            self._close(pid, now, result, prog)
            end_pct = {chip_id(t.get("uuid")): t.get("remain") for t in s.get("trays") or [] if chip_id(t.get("uuid"))}
            threading.Thread(target=self._account, args=(pid, end_pct), daemon=True).start()

    def _close(self, pid, now, result, prog):
        self.db.execute("UPDATE prints SET end=?, result=?, progress=? WHERE id=?", (now, result, prog, pid))
        self.open_print = None

    def _fetch_plan(self, job):
        """Gramm je Filament aus der Druckdatei – also das, was tatsächlich geslict und
        geschickt wurde (nicht der Projektname)."""
        if self.rec is None or not job or job == "-":
            return None
        data = self.rec.overview(force=True)
        names = {n for n, _, _ in (data or {}).get("cache", [])}
        fname = job + ".gcode.3mf"
        if fname not in names:
            return None
        return parse_slice_info(self.rec.read_small(f"/cache/{fname}", limit=200_000_000))

    def _read_plan(self, pid):
        """Beim Druckstart lesen: Wird später eine andere Datei unter gleichem Namen geschickt,
        überschreibt der Drucker sie – dann hätten wir am Ende die falsche."""
        time.sleep(45)                                   # Name steht evtl. erst nach ein paar Sekunden fest
        with self.lock:
            p = self.db.execute("SELECT job, plan FROM prints WHERE id=?", (pid,)).fetchone()
        if p is None or p["plan"]:
            return
        try:
            plan = self._fetch_plan(p["job"])
        except Exception as e:
            log(f"[Filament] Druckdatei für '{p['job']}' nicht lesbar: {type(e).__name__}: {e}")
            return
        if plan:
            with self.lock, self.db:
                self.db.execute("UPDATE prints SET plan=? WHERE id=? AND plan IS NULL", (json.dumps(plan), pid))
            log(f"[Filament] '{p['job']}': laut Druckdatei {sum(x['grams'] for x in plan):.0f} g "
                f"({', '.join(x['type'] + ' #' + x['color'] for x in plan)}).")

    # ---- Verbrauch nach Druckende ------------------------------------------
    def _account(self, pid, end_pct):
        time.sleep(20)                                   # Drucker schreibt evtl. noch
        with self.lock:
            p = self.db.execute("SELECT * FROM prints WHERE id=?", (pid,)).fetchone()
        if p is None or p["source"]:
            return
        factor = 1.0 if p["result"] == "finish" else max(0.0, min(1.0, (p["progress"] or 0) / 100))
        items, source = (json.loads(p["plan"]) if p["plan"] else None), None
        if items is None:                    # beim Start nicht geklappt -> jetzt versuchen
            try:
                items = self._fetch_plan(p["job"])
            except Exception as e:
                log(f"[Filament] Druckdatei für '{p['job']}' nicht lesbar: {type(e).__name__}: {e}")
        if items:
            source = "file"
        with self.lock, self.db:
            slots = set(json.loads(p["slots"] or "[]"))
            total = 0.0
            if items:
                start_g = json.loads(p["start_g"] or "{}")
                for it in items:
                    g = round(it["grams"] * factor, 1)
                    if g <= 0:
                        continue
                    sp = self._match(it, slots)
                    mtr = it["meters"] * factor if it.get("meters") else None
                    self._book(pid, sp, it["type"], it["color"], g, start_g=start_g, meters=mtr)
                    total += g
            else:                                        # Rückfall: AMS-Rest vorher/nachher
                source = "ams"
                start = json.loads(p["start_pct"] or "{}")
                for cid, a in start.items():
                    b = end_pct.get(cid)
                    sp = self.db.execute("SELECT * FROM spools WHERE uuid=?", (cid,)).fetchone()
                    if sp and isinstance(b, int) and 1 <= b < a and sp["weight_g"]:
                        g = round((a - b) * sp["weight_g"] / 100, 1)
                        self._book(pid, sp, sp["material"], sp["color"], g, adjust=False)
                        total += g
            self.db.execute("UPDATE prints SET grams=?, source=? WHERE id=?", (round(total, 1), source, pid))
        log(f"[Filament] '{p['job']}': {total:.0f} g verbraucht"
            f"{' (anteilig, ' + str(p['progress']) + ' %)' if factor < 1 else ''} – Quelle: "
            f"{'Druckdatei' if source == 'file' else 'AMS-Restanzeige'}.")

    def _match(self, it, slots):
        cand = self.db.execute("SELECT * FROM spools WHERE status='active' AND slot IS NOT NULL").fetchall()

        def ok(sp):
            return (str(sp["material"] or "").upper() == it["type"]
                    and str(sp["color"] or "").upper()[:6] == it["color"])
        for group in ([sp for sp in cand if sp["slot"] in slots], cand):
            hits = [sp for sp in group if ok(sp)]
            if hits:
                return hits[0]
        return None

    def _book(self, pid, sp, material, color, g, adjust=True, start_g=None, meters=None):
        mtr = round(meters if meters else grams_to_m(g, material), 2)
        self.db.execute("INSERT INTO usage(print_id,spool_id,material,color,grams,ts,meters) VALUES(?,?,?,?,?,?,?)",
                        (pid, sp["id"] if sp else None, material, color, g, time.time(), mtr))
        if sp:
            sp = self.db.execute("SELECT * FROM spools WHERE id=?", (sp["id"],)).fetchone()   # aktueller Stand
            rg = sp["remain_g"]
            if adjust and sp["chip"]:
                # Chip-Spule: ab dem Stand bei Druckbeginn rechnen (das AMS hat währenddessen evtl.
                # schon gesenkt – nicht doppelt abziehen); meldet das AMS klar weniger, gilt das AMS.
                base = (start_g or {}).get(sp["uuid"], rg)
                if base is not None:
                    rg = max(0.0, base - g)
                    w, pct = sp["weight_g"], sp["remain_pct"]
                    if w and pct and pct * w / 100 < rg - 0.02 * w:
                        rg = pct * w / 100
                    if start_g is not None:
                        start_g[sp["uuid"]] = rg      # mehrere Filamente auf derselben Spule
            elif adjust and rg is not None:
                rg = max(0.0, rg - g)
            self.db.execute("UPDATE spools SET used_g=COALESCE(used_g,0)+?, remain_g=? WHERE id=?", (g, rg, sp["id"]))

    # ---- Aktionen aus dem Webinterface -------------------------------------
    def new_roll(self, key, grams, s):
        t = next((x for x in (s.get("trays") or []) + (s.get("ext") or []) if slot_key(x) == key), None)
        if t is None or not t.get("type"):
            return False
        if chip_id(t.get("uuid")):
            return False                               # Chip-Spulen kommen automatisch
        now = time.time()
        with self.lock, self.db:
            self.db.execute("UPDATE spools SET slot=NULL, status='stored' WHERE slot=? AND status='active'", (key,))
            self.db.execute("INSERT INTO spools(uuid,chip,material,name,color,weight_g,remain_g,slot,status,first_seen,last_seen)"
                            " VALUES(NULL,0,?,?,?,?,?,?,'active',?,?)",
                            (t.get("type"), t.get("name") or "", (t.get("color") or "")[:6], grams, grams, key, now, now))
        log(f"[Filament] Fach {key}: neue Rolle {t.get('type')} #{t.get('color')} mit {grams:.0f} g eingetragen.")
        return True

    def set_empty(self, sid):
        """Als leer austragen – nicht löschen: fällt aus dem Bestand und steht unter "Leere Rollen"."""
        with self.lock, self.db:
            n = self.db.execute("UPDATE spools SET status='empty', slot=NULL, emptied=? WHERE id=? AND status<>'empty'",
                                (time.time(), sid)).rowcount
        return n > 0

    def restore(self, sid):
        """Versehentlich ausgetragen -> zurück in den Bestand (Regal)."""
        with self.lock, self.db:
            n = self.db.execute("UPDATE spools SET status='stored', emptied=NULL WHERE id=? AND status='empty'", (sid,)).rowcount
        self._seen.clear()
        return n > 0

    def set_size(self, sid, grams):
        """Rollengröße (250/500/750/1000 g …). Der Rest behält seinen Anteil, wenn er noch voll war."""
        with self.lock, self.db:
            row = self.db.execute("SELECT weight_g, remain_g FROM spools WHERE id=?", (sid,)).fetchone()
            if row is None:
                return False
            rg = row["remain_g"]
            if rg is None or (row["weight_g"] and rg >= row["weight_g"] - 0.5):
                rg = grams                     # war voll -> bleibt voll
            rg = min(rg, grams)
            self.db.execute("UPDATE spools SET weight_g=?, remain_g=?, size_set=1 WHERE id=?", (grams, rg, sid))
        return True

    def set_remain(self, sid, grams):
        with self.lock, self.db:
            n = self.db.execute("UPDATE spools SET remain_g=? WHERE id=?", (grams, sid)).rowcount
        return n > 0

    # ---- Auswertung --------------------------------------------------------
    def slot_info(self):
        """{slot: {id, remain_g, chip}} – für die AMS-Kacheln."""
        with self.lock:
            rows = self.db.execute("SELECT id, slot, remain_g, chip FROM spools WHERE status='active' AND slot IS NOT NULL").fetchall()
        return {r["slot"]: {"id": r["id"], "remain_g": r["remain_g"], "chip": r["chip"]} for r in rows}

    def overview(self, period="all", tz_min=0):
        """Bestand + Statistik. period: "all", "2026" (Jahr) oder "2026-12" (Monat);
        tz_min: Abstand der Browser-Zeitzone zu UTC in Minuten (für die Monatsgrenzen)."""
        mod = f"{int(tz_min):+d} minutes"
        if re.fullmatch(r"\d{4}-\d\d", period or ""):
            fmt, flt = "%Y-%m", period
        elif re.fullmatch(r"\d{4}", period or ""):
            fmt, flt = "%Y", period
        else:
            fmt, flt, period = None, None, "all"
        uw = f"WHERE strftime('{fmt}', ts, 'unixepoch', ?) = ?" if fmt else ""
        pw = f"AND strftime('{fmt}', start, 'unixepoch', ?) = ?" if fmt else ""
        ua = (mod, flt) if fmt else ()
        with self.lock:
            q = lambda sql, a=(): [dict(r) for r in self.db.execute(sql, a).fetchall()]  # noqa: E731
            spools = q("SELECT id,chip,material,name,color,code,weight_g,remain_g,remain_pct,used_g,slot,status,"
                       "first_seen,last_seen,emptied,size_set FROM spools ORDER BY status='empty', slot IS NULL, slot, last_seen DESC")
            prints = q("SELECT COUNT(*) n, SUM(result='finish') ok, SUM(result='failed') failed, "
                       "SUM(CASE WHEN end IS NOT NULL THEN end-start END) secs, SUM(grams) grams FROM prints "
                       f"WHERE end IS NOT NULL {pw}", ua)[0]
            if period == "all":            # letzte 12 Monate
                chart = q("SELECT strftime('%Y-%m', ts, 'unixepoch', ?) k, SUM(grams) g FROM usage GROUP BY k "
                          "ORDER BY k DESC LIMIT 12", (mod,))
            elif fmt == "%Y":              # die Monate dieses Jahres
                chart = q(f"SELECT strftime('%Y-%m', ts, 'unixepoch', ?) k, SUM(grams) g FROM usage {uw} GROUP BY k "
                          "ORDER BY k DESC", (mod,) + ua)
            else:                          # die Tage dieses Monats
                chart = q(f"SELECT strftime('%Y-%m-%d', ts, 'unixepoch', ?) k, SUM(grams) g FROM usage {uw} GROUP BY k "
                          "ORDER BY k DESC", (mod,) + ua)
            prints["meters"] = q(f"SELECT SUM(meters) m FROM usage {uw}", ua)[0]["m"]
            materials = q(f"SELECT material, SUM(grams) g, SUM(meters) m FROM usage {uw} GROUP BY material ORDER BY g DESC", ua)
            colors = q(f"SELECT material, color, SUM(grams) g, SUM(meters) m FROM usage {uw} GROUP BY material, color "
                       "ORDER BY g DESC LIMIT 12", ua)
            recent = q(f"SELECT job, start, end, result, progress, grams, source, "
                       f"(SELECT SUM(meters) FROM usage u WHERE u.print_id=prints.id) m FROM prints WHERE end IS NOT NULL {pw} "
                       "ORDER BY start DESC LIMIT 15", ua)
            years = [r["y"] for r in q("SELECT DISTINCT strftime('%Y', start, 'unixepoch', ?) y FROM prints "
                                        "WHERE end IS NOT NULL ORDER BY y DESC", (mod,))]
            months = [r["m"] for r in q("SELECT DISTINCT strftime('%Y-%m', start, 'unixepoch', ?) m FROM prints "
                                         "WHERE end IS NOT NULL ORDER BY m DESC", (mod,))]
            summ = {}
            for name, f in (("month", "%Y-%m"), ("year", "%Y")):
                summ[name] = q("SELECT strftime(?, 'now', ?) k, COUNT(*) n, SUM(result='failed') failed, "
                               "SUM(end-start) secs, SUM(grams) grams FROM prints WHERE end IS NOT NULL "
                               "AND strftime(?, start, 'unixepoch', ?) = strftime(?, 'now', ?)",
                               (f, mod, f, mod, f, mod))[0]
                summ[name]["meters"] = q("SELECT SUM(meters) m FROM usage WHERE strftime(?, ts, 'unixepoch', ?) = "
                                         "strftime(?, 'now', ?)", (f, mod, f, mod))[0]["m"]
            summ["all"] = q("SELECT COUNT(*) n, SUM(result='failed') failed, SUM(end-start) secs, SUM(grams) grams "
                            "FROM prints WHERE end IS NOT NULL")[0]
            summ["all"]["meters"] = q("SELECT SUM(meters) m FROM usage")[0]["m"]
        return {"spools": spools, "prints": prints, "chart": chart, "materials": materials, "colors": colors,
                "recent": recent, "period": period, "years": years, "months": months, "summary": summ}

    def backup_to(self, target):
        """Saubere Kopie der Datenbank (auch während sie benutzt wird)."""
        with self.lock:
            dst = sqlite3.connect(str(target))
            try:
                self.db.backup(dst)
            finally:
                dst.close()


class Controller:
    """Verbindet Webinterface, Automatik, Drucker und Steckdose (thread-sicher)."""

    def __init__(self, printer, plug, auto, notify, remain=None, rec=None, fdb=None):
        self.printer = printer
        self.rec = rec
        self.fdb = fdb
        self.remain = remain or RemainCache(None)
        self.plug = plug
        self.auto = auto
        self.notify = notify
        self.lock = threading.Lock()          # serialisiert Automatik + manuelles Schalten
        self._plug_cache = (0.0, None)

    def plug_state(self):
        ts, val = self._plug_cache
        if time.time() - ts > 3:
            try:
                val = self.plug.state()
            except Exception:
                val = None
            self._plug_cache = (time.time(), val)
        return val

    def status(self, lang="de"):
        now = time.time()
        connected = self.printer.connected and now - self.printer.last_msg < 600
        snap = self.printer.snapshot() if connected else None
        plug = self.plug_state()
        # Nur als Anzeige für die Seite – beim Klicken wird mit frischen Daten erneut geprüft
        if plug != "ON":
            off_reasons = [("plug_not_on", {})]
        elif not connected:
            off_reasons = [("printer_unreach", {})]
        else:
            off_reasons = []
            if snap["state"] in AutoOff.ACTIVE or snap["state"] == "UNKNOWN":
                off_reasons.append(("printer_active", {"st": snap["state"]}))
            off_reasons += busy_reasons(snap, self.auto.upgrade_ok, self.auto.cooldown_temp)
            if self.rec is not None and self.rec.busy:
                off_reasons.append(("rec_busy", {}))
        if snap is not None:
            if self.fdb is not None:          # Spulen ohne Chip: mitgerechneter Rest in Gramm
                info = self.fdb.slot_info()
                for t in (snap.get("trays") or []) + (snap.get("ext") or []):
                    a = info.get(slot_key(t))
                    if a and not a["chip"] and a["remain_g"] is not None:
                        t["spool_g"] = round(a["remain_g"])
            snap["trays"] = self.remain.apply(snap.get("trays") or [])
            stg = snap.get("stg_cur")
            snap["stage_text"] = stage_name(stg, lang) if stg not in IDLE_STAGES | {None} else None
        return {
            "connected": connected,
            "printer": snap,
            "plug": plug,
            "auto": self.auto.info(now, lang),
            "dry_run": self.auto.dry_run,
            "keep_on": self.auto.keep_on,
            "recordings": self.rec is not None,
            "filament": self.fdb is not None,
            "keep_possible": bool(self.auto.watching or self.auto.pending),
            "off_reasons": [fmt_reason(r, lang) for r in off_reasons],
            # Reine Hinweise (Stufe 3/4), zu denen Bambu keinen Text veröffentlicht, sind interne
            # Meldungen – der Drucker zeigt sie nicht an, Bambu Studio blendet sie aus. Wir auch.
            # (Im Log und in Pushover bei Pause/Abbruch bleiben sie zur Fehlersuche erhalten.)
            "errors": [e for e in (printer_errors(snap, self.auto.catalog, lang) if snap else [])
                       if e["level"] <= 2 or e["text"]],
        }

    def refresh(self):
        """Fordert beim Drucker sofort einen kompletten Status an (höchstens alle 5 s)."""
        now = time.time()
        if not self.printer.connected:
            return False
        if now - getattr(self, "_last_refresh", 0) >= 5:
            self._last_refresh = now
            self.printer.push_all()
        self._plug_cache = (0.0, None)        # Steckdose ebenfalls neu abfragen
        return True

    def reset_remain(self, ams, slot, lang="de"):
        """Gemerkten Restwert der Spule in AMS/Fach verwerfen (z. B. nach Refill mit alten Chips)."""
        snap = self.printer.snapshot() if self.printer.connected else None
        tray = next((t for t in (snap or {}).get("trays") or []
                     if t.get("ams") == ams and t.get("slot") == slot), None)
        if not tray or not self.remain.reset(tray):
            return False, tr("remain_nores", lang)
        log(f"[Restwerte] AMS {ams + 1} Fach {slot + 1}: gemerkter Wert zurückgesetzt.")
        return True, tr("remain_reset", lang, ams=ams + 1, slot=slot + 1)

    def filament(self, lang="de", query=""):
        """Bestand + Statistik + die aktuell eingelegten Fächer (für "Neue Rolle")."""
        q = dict(x.split("=", 1) for x in query.split("&") if "=" in x)
        tz = q.get("tz", "0")
        data = self.fdb.overview(q.get("p", "all"), int(tz) if re.fullmatch(r"-?\d{1,4}", tz) else 0)
        snap = self.printer.snapshot() if self.printer.connected else None
        assigned = self.fdb.slot_info()
        slots = []
        for t in ((snap or {}).get("trays") or []) + ((snap or {}).get("ext") or []):
            key = slot_key(t)
            slots.append({"key": key, "ams": t.get("ams"), "slot": t.get("slot"), "type": t.get("type") or "",
                          "name": t.get("name") or "", "color": t.get("color") or "",
                          "chip": bool(chip_id(t.get("uuid"))), "spool": assigned.get(key, {}).get("id")})
        data["slots"] = slots
        return data

    def filament_action(self, path, query, lang="de"):
        q = dict(x.split("=", 1) for x in query.split("&") if "=" in x)
        try:
            grams = float(q.get("g", "0").replace(",", "."))
        except ValueError:
            grams = -1
        m = re.fullmatch(r"/api/filament/(new|empty|restore|remain|size)/([A-Za-z0-9-]{1,12})", path)
        if not m:
            return False, "?"
        act, arg = m.groups()
        if act == "new":
            if not SLOT_RE.fullmatch(arg) or not 1 <= grams <= 10000:
                return False, tr("fil_bad", lang)
            snap = self.printer.snapshot() if self.printer.connected else {}
            ok = self.fdb.new_roll(arg, grams, snap)
            return ok, tr("fil_new" if ok else "fil_bad", lang)
        if not arg.isdigit():
            return False, tr("fil_bad", lang)
        if act == "empty":
            ok = self.fdb.set_empty(int(arg))
            return ok, tr("fil_empty" if ok else "fil_bad", lang)
        if act == "restore":
            ok = self.fdb.restore(int(arg))
            return ok, tr("fil_restore" if ok else "fil_bad", lang)
        if act == "size":
            if grams not in (250, 500, 750, 1000, 2000, 3000):
                return False, tr("fil_bad", lang)
            ok = self.fdb.set_size(int(arg), grams)
            return ok, tr("fil_size" if ok else "fil_bad", lang)
        if not 0 <= grams <= 10000:
            return False, tr("fil_bad", lang)
        ok = self.fdb.set_remain(int(arg), grams)
        return ok, tr("fil_remain" if ok else "fil_bad", lang)

    def keep_on(self, value, lang="de"):
        """Ausschalten nach dem laufenden Druck einmalig aussetzen bzw. wieder aktivieren."""
        with self.lock:
            if not self.auto.set_keep_on(value):
                return False, tr("keep_nojob", lang)
        return True, tr("keep_set" if value else "keep_unset", lang)

    def switch_on(self, lang="de"):
        try:
            res = self.plug.on()
            self._plug_cache = (0.0, None)
            log(f"[Web] Steckdose EIN -> {res}")
            return True, tr("sw_on_ok", lang)
        except Exception as e:
            return False, tr("sw_plug_err", lang, e=e)

    def switch_off(self, lang="de"):
        """Manuelles Ausschalten – nur, wenn ALLE Sicherheitsprüfungen bestanden sind."""
        with self.lock:
            try:
                if self.plug.state() != "ON":
                    return True, tr("sw_already_off", lang)
            except Exception as e:
                return False, tr("sw_plug_err", lang, e=e)

            if not self.printer.connected:
                return False, tr("sw_unreach", lang)
            if self.rec is not None and self.rec.busy:
                return False, tr("sw_rec_busy", lang)

            # Frischen Gesamtstatus anfordern und bis zu 10 s darauf warten
            asked = time.time()
            self.printer.push_all()
            while time.time() - asked < 10 and self.printer.last_msg <= asked:
                time.sleep(0.5)
            if self.printer.last_msg <= asked:
                return False, tr("sw_no_fresh", lang)

            s = self.printer.snapshot()
            reasons = []
            if s["state"] in AutoOff.ACTIVE or s["state"] == "UNKNOWN":
                reasons.append(("printer_active", {"st": s["state"]}))
            reasons += busy_reasons(s, self.auto.upgrade_ok, self.auto.cooldown_temp)
            if reasons:
                log(f"[Web] Ausschalten verweigert: {fmt_reasons(reasons)}")
                return False, tr("sw_refused", lang, reasons=fmt_reasons(reasons, lang))

            if self.auto.dry_run:
                log("[Web] TESTMODUS: Würde Steckdose AUSSCHALTEN.")
                return True, tr("sw_dry", lang)
            try:
                res = self.plug.off()
            except Exception as e:
                return False, tr("sw_error", lang, e=e)
            self._plug_cache = (0.0, None)
            self.auto.clear()
            log(f"[Web] Steckdose AUS (manuell) -> {res}")
            return True, tr("sw_off_ok", lang)


def start_web(ctrl, port):
    thumb_cache = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):       # keine Zugriffslogs ins Journal
            pass

        def _send(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _json(self, code, obj):
            self._send(code, json.dumps(obj, ensure_ascii=False))

        def _route(self):
            """Pfad und Sprache (?lang=de|en) trennen."""
            path, _, query = self.path.partition("?")
            lang = "en" if "lang=en" in query.split("&") else "de"
            return path, lang

        def do_GET(self):
            path, lang = self._route()
            if path in ("/", "/index.html", "/filament"):
                self._send(200, WEB_PAGE, "text/html")
            elif path == "/api/status":
                self._json(200, ctrl.status(lang))
            elif path == "/api/filament" and ctrl.fdb is not None:
                self._json(200, ctrl.filament(lang, self.path.partition("?")[2]))
            elif path.startswith("/api/rec/") and ctrl.rec is not None:
                self._rec(path)
            else:
                self._json(404, {"error": "not found"})

        def _rec(self, path):
            rec = ctrl.rec
            if path == "/api/rec/list":
                return self._json(200, rec.public())
            m = re.fullmatch(r"/api/rec/(rec|tl|thumb|tlthumb)/([A-Za-z0-9._-]{1,160})", path)
            hit = rec.resolve(m.group(1), m.group(2)) if m else None
            if not hit:
                return self._json(404, {"error": "not found"})
            kind, name = m.group(1), m.group(2)
            fpath, size = hit
            try:
                if kind in ("thumb", "tlthumb"):
                    data = thumb_cache.get(name) or rec.read_small(fpath)
                    if len(thumb_cache) > 400:
                        thumb_cache.clear()
                    thumb_cache[name] = data
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "private, max-age=86400")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                start, end = 0, size - 1
                rng = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "").strip())
                partial = bool(rng and (rng.group(1) or rng.group(2)))
                if partial:
                    if rng.group(1):
                        start = int(rng.group(1))
                        if rng.group(2):
                            end = min(int(rng.group(2)), size - 1)
                    else:
                        start = max(0, size - int(rng.group(2)))
                    if start > end or start >= size:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.end_headers()
                        return
                length = end - start + 1
                self.send_response(206 if partial else 200)
                ctype = "video/mp4" if name.endswith(".mp4") else "video/x-msvideo" if name.endswith(".avi") else "application/octet-stream"
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(length))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("X-Accel-Buffering", "no")       # nginx: nicht zwischenspeichern
                if partial:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.end_headers()
                rec.stream(fpath, start, length, self.wfile.write)
            except (BrokenPipeError, ConnectionResetError):
                pass                                  # Browser hat abgebrochen (z. B. beim Spulen)
            except Exception as e:
                log(f"[Aufnahmen] Übertragung fehlgeschlagen: {type(e).__name__}")

        def do_POST(self):
            # Schutz gegen fremde Webseiten (CSRF): nur unsere eigene Seite setzt diesen Header
            if self.headers.get("X-Requested-With") != "x2d":
                return self._json(403, {"ok": False, "message": "forbidden"})
            path, lang = self._route()
            if path == "/api/refresh":
                return self._json(200, {"ok": ctrl.refresh()})
            if path == "/api/plug/on":
                ok, msg = ctrl.switch_on(lang)
            elif path == "/api/plug/off":
                ok, msg = ctrl.switch_off(lang)
            elif path in ("/api/keep/on", "/api/keep/off"):
                ok, msg = ctrl.keep_on(path.endswith("/on"), lang)
            elif path.startswith("/api/filament/") and ctrl.fdb is not None:
                ok, msg = ctrl.filament_action(path, self.path.partition("?")[2], lang)
            elif re.fullmatch(r"/api/remain/reset/\d{1,2}/\d{1,2}", path):
                ams, slot = (int(x) for x in path.rsplit("/", 2)[1:])
                ok, msg = ctrl.reset_remain(ams, slot, lang)
            else:
                return self._json(404, {"ok": False, "message": "not found"})
            self._json(200, {"ok": ok, "message": msg})

    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log(f"[Web] Webinterface läuft auf http://127.0.0.1:{port}")


# --------------------------------------------------------------------------
def main():
    if not CONFIG_FILE.exists():
        sys.exit(f"Konfiguration fehlt: {CONFIG_FILE} (siehe config.ini.example)")
    # Kommentare hinter Werten erlauben ("wert   # Kommentar"); ein # direkt im Wert ohne Leerzeichen davor bleibt erhalten
    cfg = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=("#",))
    cfg.read(CONFIG_FILE, encoding="utf-8")

    pr = cfg["printer"]
    pl = cfg["plug"]
    ao = cfg["autooff"]
    # Sprache der Pushover-Nachrichten (Webinterface: wählbar im Browser, Log: immer deutsch)
    lang = (cfg.get("general", "language", fallback="de") or "de").strip().lower()
    if lang not in ("de", "en"):
        log(f"[Konfig] Unbekannte Sprache '{lang}', nehme 'de'.")
        lang = "de"

    plug = TasmotaPlug(pl.get("ip"), pl.get("user", "admin"), pl.get("password", ""))
    printer = Printer(pr.get("ip"), pr.get("serial"), pr.get("access_code"),
                      fingerprint=pr.get("tls_fingerprint", ""))

    notify = NoNotify()
    if cfg.has_section("pushover") and cfg["pushover"].getboolean("enabled", False):
        po = cfg["pushover"]
        prios = {}
        for key in DEFAULT_PRIOS:
            if key in po:
                try:
                    raw = po.get(key).strip().lower()
                    # "off" (oder aus/none/no/false) = für dieses Ereignis keine Nachricht
                    v = -2 if raw in ("off", "aus", "none", "no", "false", "nein") else int(raw)
                    if not -2 <= v <= 2:
                        raise ValueError
                    prios[key] = v
                except ValueError:
                    log(f"[Pushover] Ungültiger Wert für {key} ('{po.get(key)}'), "
                        f"nehme Standard {DEFAULT_PRIOS[key]}.")
        notify = Pushover(po.get("token"), po.get("user"), prios)
        log("[Pushover] aktiviert – Prioritäten: " +
            ", ".join(f"{k[5:]}={'off' if v <= -2 else v}" for k, v in notify.prios.items()))

    upgrade_ok = {x.strip() for x in
                  ao.get("upgrade_ok_states", "IDLE, UPGRADE_SUCCESS").split(",") if x.strip()}

    catalog = ErrorCatalog(os.environ.get("STATE_DIRECTORY"), pr.get("serial"))

    auto = AutoOff(
        plug,
        cooldown_temp=ao.getfloat("cooldown_temp", 50),
        delay_min=ao.getfloat("delay_min", 30),
        also_on_fail=ao.getboolean("also_on_fail", False),
        dry_run=ao.getboolean("dry_run", True),
        notify=notify,
        upgrade_ok=upgrade_ok,
        store=StateStore(os.environ.get("STATE_DIRECTORY")) if os.environ.get("STATE_DIRECTORY") else NoStore(),
        lang=lang,
        catalog=catalog,
    )
    if not os.environ.get("STATE_DIRECTORY"):
        log("[Status] Kein STATE_DIRECTORY gesetzt – Überwachung übersteht keinen Neustart.")
    interval = ao.getint("log_interval_s", 60)

    log(f"Start – Modus: {'TESTMODUS (schaltet nicht)' if auto.dry_run else 'SCHARF'}")
    log(f"Firmware-Status, die als ruhig gelten: {', '.join(sorted(upgrade_ok))}")
    try:
        log(f"[Steckdose] erreichbar, Zustand: {plug.state()}")
    except Exception as e:
        log(f"[Steckdose] WARNUNG – nicht erreichbar: {e}")

    printer.on_cert_mismatch = lambda: notify.send(
        tr("po_cert_t", lang), tr("po_cert", lang, ip=printer.ip), "prio_cert")

    remain = RemainCache(os.environ.get("STATE_DIRECTORY"))
    fdb = None
    if os.environ.get("STATE_DIRECTORY"):
        try:
            fdb = FilamentDB(Path(os.environ["STATE_DIRECTORY"]) / "filament.db")
            log("[Filament] Datenbank bereit.")
        except Exception as e:
            log(f"[Filament] Datenbank nicht verfügbar: {e}")
    rec = None
    history = PrintHistory(os.environ.get("STATE_DIRECTORY"))
    if cfg.has_section("recordings") and cfg["recordings"].getboolean("enabled", False):
        rc = cfg["recordings"]
        rec = Recordings(pr["ip"], pr["access_code"],
                         rc.get("tls_fingerprint", "") or pr.get("tls_fingerprint", ""),
                         keep=rc.getint("keep_recordings", 3), cleanup=rc.getboolean("cleanup", True),
                         dry_run=rc.getboolean("cleanup_dry_run", True), notify=notify, lang=lang,
                         history=history)
        log(f"[Aufnahmen] aktiv – behalte die vollen Aufnahmen der letzten {rec.keep} Drucke"
            f"{' (TESTMODUS: löscht nichts)' if rec.dry_run else ''}" if rec.cleanup else
            "[Aufnahmen] aktiv – nur anzeigen, Aufräumen aus.")

        def rec_loop():
            time.sleep(60)
            while True:
                try:
                    if printer.connected and time.time() - printer.last_msg < 600:
                        rec.maybe_cleanup(printer.snapshot()["state"])
                except Exception as e:
                    log(f"[Aufnahmen] Aufräumen fehlgeschlagen: {type(e).__name__}: {e}")
                time.sleep(120)
        threading.Thread(target=rec_loop, daemon=True).start()
        auto.hold = lambda: rec.busy

        if cfg.has_section("backup") and cfg["backup"].getboolean("enabled", False) and cfg["backup"].get("dir", "").strip():
            bc = cfg["backup"]
            rec.backup = Backup(rec, bc["dir"].strip(), timelapse=bc.getboolean("timelapse", True),
                                printfiles=bc.getboolean("printfiles", True), videos=bc.getboolean("videos", False),
                                tz=bc.get("timezone", "UTC").strip(),
                                state_dir=os.environ.get("STATE_DIRECTORY"))
            what = [w for w, on in (("Zeitraffer", rec.backup.timelapse), ("Druckdateien", rec.backup.printfiles),
                                    ("Videos", rec.backup.videos)) if on]
            log(f"[Backup] aktiv – Ziel {bc['dir'].strip()} ({', '.join(what) or 'nichts ausgewählt'}).")

            retry_s = max(0.25, bc.getfloat("retry_hours", 3)) * 3600

            def backup_loop():          # eigener Faden: ein hängendes NAS bremst sonst nichts aus
                bk = rec.backup
                time.sleep(90)
                while True:
                    now = time.time()
                    if now >= bk.next_try and printer.connected and now - printer.last_msg < 600:
                        if bk.probe():
                            if bk.offline_since:
                                log("[Backup] Ziel wieder erreichbar – hole Versäumtes nach.")
                                bk.offline_since = None
                            try:
                                bk.run()
                            except Exception as e:
                                log(f"[Backup] Fehler: {type(e).__name__}: {e}")
                            bk.next_try = time.time() + 600
                        else:
                            bk.offline_since = bk.offline_since or now
                            bk.next_try = now + retry_s
                            log(f"[Backup] Ziel nicht erreichbar (NAS aus?) – nächster Versuch "
                                f"{time.strftime('%d.%m. %H:%M', time.gmtime(bk.next_try))} UTC.")
                    time.sleep(60)
            threading.Thread(target=backup_loop, daemon=True).start()
    if fdb is not None:
        fdb.rec = rec
        if rec is not None and rec.backup is not None:
            rec.backup.fdb = fdb
    ctrl = Controller(printer, plug, auto, notify, remain, rec, fdb)
    if cfg.has_section("web") and cfg["web"].getboolean("enabled", False):
        start_web(ctrl, cfg["web"].getint("port", 8088))

    printer.start()
    last_log = last_push = 0.0
    try:
        while True:
            time.sleep(5)
            now = time.time()
            # Nur mit frischen Daten entscheiden (nicht nach Verbindungsabbruch)
            if not printer.connected or now - printer.last_msg > 600:
                auto.quiet_since = None
                auto.confirm_at = None
                continue
            s = printer.snapshot()
            with ctrl.lock:
                auto.check(s, now, printer.last_msg, printer.push_all)
            remain.update(s.get("trays") or [])
            history.update(s, now)
            if fdb is not None:
                fdb.update(s, now)

            if now - last_log >= interval:
                last_log = now
                noz = "/".join(f"{t:.0f}" for t in s["nozzles"]) or "?"
                log(f"{s['state']:8} {s['percent']}%  Schicht {s['layer']}/{s['layers']}  "
                    f"Rest {s['remaining']} min  Düsen {noz} °C  Bett {s['bed']} °C  "
                    f"FW {s['upgrade_status']}  Upload {s['upload_status']}  "
                    f"Stufe {s['stg_cur']}  Job {s['job']}")
            if now - last_push >= 300:
                last_push = now
                printer.push_all()
    except KeyboardInterrupt:
        log("Beendet.")


if __name__ == "__main__":
    main()
