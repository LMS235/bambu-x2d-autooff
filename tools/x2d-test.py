#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 Florian Lamml
#
# This program is free software; you can redistribute it and/or modify it under
# the terms of the GNU General Public License as published by the Free Software
# Foundation; either version 2 of the License, or (at your option) any later version.
# This program is distributed WITHOUT ANY WARRANTY. See the LICENSE file for details.
"""
Bambu Lab X2D – reiner Lese-Test (verändert nichts am Drucker).

Das Script verbindet sich per MQTT mit dem Drucker im LAN, fragt einmal
den kompletten Status an ("pushall") und zeigt dann laufend an, was der
Drucker meldet. Es sendet KEINE Steuerbefehle.

Voraussetzung am Drucker: LAN Only + Developer Mode eingeschaltet.

Installation:   pip install paho-mqtt
Start:          python x2d-test.py [pfad/zur/config.ini]
                IP, Seriennummer und Access Code kommen aus der config.ini
                (Abschnitt [printer]) – gesucht wird der angegebene Pfad,
                sonst config.ini im aktuellen Ordner bzw. neben dem Script.
                Gibt es keine, werden die Werte abgefragt.

Ausgaben:
  - Die erste Nachricht wird komplett in der Konsole angezeigt.
  - bambu_report.txt: kompletter aktueller Druckerstatus, lesbar formatiert,
    Seriennummer unkenntlich gemacht -> diese Datei zum Auswerten weiterschicken.
  - bambu_raw.jsonl: alle Rohnachrichten (eine pro Zeile).
Beenden mit Strg+C.
"""

import json
import ssl
import sys
import time

try:
    import paho.mqtt.client as mqtt
except ImportError:
    sys.exit("Bitte zuerst installieren:  pip install paho-mqtt")

RAW_FILE = "bambu_raw.jsonl"
REPORT_FILE = "bambu_report.txt"

state = {}
message_count = [0]


def mask(text, serial):
    """Seriennummer in Ausgaben unkenntlich machen (zum Weiterschicken)."""
    if serial and len(serial) > 4:
        text = text.replace(serial, serial[:3] + "*" * (len(serial) - 5) + serial[-2:])
    return text


def write_report(serial):
    """Schreibt den kompletten, zusammengeführten Druckerstatus lesbar in eine Datei."""
    lines = [
        "Bambu Lab Lesetest – Bericht",
        f"Erstellt: {time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"Empfangene Nachrichten: {message_count[0]}",
        "",
        "Oberste Bereiche: " + ", ".join(sorted(state.keys())),
        "Felder in 'print': " + ", ".join(sorted(state.get("print", {}).keys())),
        "",
        "=== Kompletter Status (JSON) ===",
        json.dumps(state, indent=2, ensure_ascii=False, sort_keys=True),
    ]
    with open(REPORT_FILE, "w", encoding="utf-8") as f:
        f.write(mask("\n".join(lines), serial))


def deep_merge(dst, src):
    """Der Drucker schickt oft nur geänderte Felder -> zusammenführen."""
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            deep_merge(dst[k], v)
        else:
            dst[k] = v


def show_summary():
    p = state.get("print", {})
    if not p:
        return
    print(
        time.strftime("%H:%M:%S"),
        f"| Status: {p.get('gcode_state', '?')}",
        f"| Fortschritt: {p.get('mc_percent', '?')}%",
        f"| Schicht: {p.get('layer_num', '?')}/{p.get('total_layer_num', '?')}",
        f"| Rest: {p.get('mc_remaining_time', '?')} min",
        f"| Düse: {p.get('nozzle_temper', '?')}°C",
        f"| Bett: {p.get('bed_temper', '?')}°C",
        f"| Job: {p.get('subtask_name') or '-'}",
    )


def load_printer_config():
    """Zugangsdaten aus der config.ini des Auto-Off-Dienstes lesen (falls vorhanden)."""
    import configparser
    from pathlib import Path
    candidates = [Path(a) for a in sys.argv[1:2]] + [
        Path.cwd() / "config.ini", Path(__file__).resolve().parent / "config.ini"]
    for path in candidates:
        if not path.is_file():
            continue
        cfg = configparser.ConfigParser(inline_comment_prefixes=("#",))
        try:
            cfg.read(path, encoding="utf-8")
            pr = cfg["printer"]
            ip, serial, code = pr["ip"].strip(), pr["serial"].strip(), pr["access_code"].strip()
        except (KeyError, configparser.Error, OSError) as e:
            print(f"⚠️  {path}: Abschnitt [printer] unvollständig/unlesbar ({e.__class__.__name__}).")
            continue
        if ip and serial and code:
            print(f"Zugangsdaten aus {path} gelesen.")
            return ip, serial, code
    if len(sys.argv) > 1:
        print(f"⚠️  {sys.argv[1]} nicht gefunden.")
    return None


def main():
    found = load_printer_config()
    if found:
        ip, serial, code = found
    else:
        ip = input("Drucker-IP: ").strip()
        serial = input("Seriennummer: ").strip()
        code = input("Access Code: ").strip()

    def on_connect(client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            print(f"\n❌ Verbindung abgelehnt: {reason_code}")
            print("   -> Access Code prüfen, LAN Only + Developer Mode eingeschaltet?")
            return
        print(f"\n✅ Verbunden mit {ip}. Warte auf Daten ...\n")
        client.subscribe(f"device/{serial}/report")
        # Einmal den kompletten Status anfordern (reine Leseanfrage)
        client.publish(
            f"device/{serial}/request",
            json.dumps({"pushing": {"sequence_id": "1", "command": "pushall"}}),
        )

    def on_disconnect(client, userdata, flags, reason_code, properties):
        print(f"⚠️  Verbindung getrennt ({reason_code})")

    first_message = [True]

    def on_message(client, userdata, msg):
        try:
            data = json.loads(msg.payload)
        except ValueError:
            return
        with open(RAW_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(data, ensure_ascii=False) + "\n")
        message_count[0] += 1
        deep_merge(state, data)
        write_report(serial)
        if first_message[0]:
            first_message[0] = False
            print("📦 Erste Nachricht empfangen – kompletter Inhalt:\n")
            print(mask(json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True), serial))
            print(f"\n(Wird laufend in {REPORT_FILE} aktualisiert)\n")
        show_summary()

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                         client_id=f"lesetest-{int(time.time())}")
    client.username_pw_set("bblp", code)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False          # Drucker hat selbstsigniertes Zertifikat
    ctx.verify_mode = ssl.CERT_NONE
    client.tls_set_context(ctx)
    client.on_connect = on_connect
    client.on_disconnect = on_disconnect
    client.on_message = on_message

    print(f"Verbinde mit {ip}:8883 ...")
    try:
        client.connect(ip, 8883, keepalive=60)
    except Exception as e:
        sys.exit(f"❌ Keine Verbindung möglich: {e}\n"
                 "   -> IP korrekt? PC im selben Netz? Developer Mode an?")

    try:
        client.loop_forever()
    except KeyboardInterrupt:
        if state:
            write_report(serial)
            print(f"\nBeendet. Bitte die Datei {REPORT_FILE} schicken "
                  f"(Seriennummer ist darin unkenntlich gemacht).")
        else:
            print("\nBeendet – keine Daten empfangen.")
        client.disconnect()


if __name__ == "__main__":
    main()
