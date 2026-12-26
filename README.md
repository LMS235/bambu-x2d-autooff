# Bambu Lab X2D Auto-Off

**Safe auto power-off – plus live dashboard, filament database, timelapses & recordings, NAS backup.**

Monitor and control a **Bambu Lab X2D** 3D printer from your local network:

- **Safe automatic power-off** via a **Tasmota smart plug** after printing – only once the printer has cooled down and is really idle, never during firmware updates or AMS drying; *keep on after this print* skips it once
- **Live web dashboard** (German/English, light/dark) – progress, ETA, temperatures, nozzles, AMS with drying status and remaining filament, external spool, printer messages in plain language – with a smart-plug **on/off switch**
- **Filament database** – every spool the printer has ever seen (with or without RFID chip), remaining grams with a traffic light, usage per print in grams and metres straight from the print file, statistics per month and year
- **Timelapses and camera recordings** from the printer's USB stick – watch them in the browser, a whole print as one video, named after the model; old full recordings are cleaned up automatically
- **NAS backup** of timelapses and print files, robust against a NAS that sleeps at night
- Optional **Pushover notifications** for finished, failed or paused prints – with the reason in plain language

🇩🇪 [Deutsche Version](README.de.md)

> ⚠️ **Disclaimer:** This project cuts the power of a 3D printer. Use it at your own risk. It is not affiliated with or endorsed by Bambu Lab. Always test it in dry-run mode first.

---

## Screenshots

<p>
  <img src="docs/screenshots/dashboard-en.png" alt="Web interface while printing (light)" width="62%">
  &nbsp;
  <img src="docs/screenshots/dashboard-de-mobile.png" alt="Web interface on a phone, German, dark" width="30%">
</p>
<p>
  <img src="docs/screenshots/finished-en.png" alt="Print finished – automatic switch-off counting down" width="62%">
  &nbsp;
  <img src="docs/screenshots/recordings-en.png" alt="Recordings: timelapses and full recordings per print" width="34%">
</p>

*Demo data. Left: printing – switch-off locked with the reasons shown, AMS drying, filament summary. Right: phone, German, dark mode. Bottom: print finished, automation counting down to switch-off; recordings from the printer's USB stick.*

## Features

- **Read-only printer access** via local MQTT (no cloud, no commands sent to the printer except a status request)
- **Safe auto-off** – the plug is switched off only when *everything* is quiet:
  - a print was observed and the printer reports `FINISH`
  - no firmware update, no file upload, no calibration or other special action
  - no AMS drying, no heater active (all target temperatures 0)
  - all nozzles below a configurable temperature (default 50 °C)
  - this state lasts for a configurable time (default 30 min)
  - a fresh full status is requested and checked right before switching
  - **unknown or missing values block switching** – when in doubt, the printer stays on
- **Survives restarts** of the server: the watched print is remembered and only resumed if the printer still reports the same job
- **Never switches off** after merely powering the printer on – only after a print it has seen
- **Web interface** (optional, LAN only): status, progress, ETA, temperatures, nozzle info, AMS slots, drying status and remaining filament (last known value kept per Bambu spool, since the AMS reports 100 % for unused spools after power-on; a small ↺ per spool discards it), external spool, fans, light, storage, Wi-Fi, AI features, printer errors (with a link to Bambu Lab's explanation), plug on/off – the *off* button uses the same safety checks, and *Keep on after this print* skips the automatic switch-off once (e.g. when the next print follows right away)
- **Filament database**: every spool the printer has seen, remaining grams with traffic light (also for spools without chip), usage per print in g and m from the print file, statistics per month / year – see [Filament database](#filament-database)
- **Camera recordings** (optional): the X2D records every print in full on its USB stick (~250 MB every 10 minutes). The web interface lists them per print with a preview and plays them in the browser; older recordings are deleted automatically, only the last N prints are kept – see [Recordings](#recordings)
- **Pushover notifications** (optional) for print finished, failed, paused, printer errors, plug switched off – priority configurable per event
- **Printer errors in plain language** (German/English) in the web interface and in Pushover messages, e.g. *“Purged filament has piled up in the waste chute …”* – see [Error texts](#error-texts)
- **Works with any Tasmota plug** (tested with Delock 11826)
- **Light / dark / automatic** design (follows the device by default), switchable in the web interface
- **German and English**: web interface with DE|EN toggle (defaults to the browser language), Pushover messages in the language set in `config.ini` (`[general] language`). The system log (`journalctl`) is German only.

## Tested with

| Component | Version |
|---|---|
| Printer | Bambu Lab X2D (2 nozzles, AMS 2 Pro, external spool) |
| Plug | Delock 11826 (Tasmota) |
| Server | Ubuntu 24.04 LTS, Python 3.12, nginx 1.24 |

Other Bambu models (X1, P1, A1, H2D …) use the same protocol and may work, but are **not tested**. The nozzle mapping (extruder 1 = left/main nozzle) and the external spool handling are specific to the X2D.

## Requirements on the printer

- Printer and server in the same network
- Printer IP, serial number and **LAN access code** (printer display → network settings)
- Depending on firmware, *LAN Only* + *Developer Mode* may be required for MQTT access. In our tests reading the status also worked in cloud mode.

## Installation

All commands as root.

```bash
# 1. System user without login
useradd --system --no-create-home --shell /usr/sbin/nologin x2d

# 2. Files
mkdir /opt/x2d-printer
cp x2d-autooff.py config.ini.example /opt/x2d-printer/
cp tools/x2d-test.py /opt/x2d-printer/

# 3. Python environment
apt install -y python3-venv
python3 -m venv /opt/x2d-printer/venv
/opt/x2d-printer/venv/bin/pip install paho-mqtt requests

# 4. Configuration
cd /opt/x2d-printer
cp config.ini.example config.ini
vi config.ini                         # IPs, serial, access code, plug password
chown -R root:root /opt/x2d-printer
chown root:x2d config.ini && chmod 640 config.ini

# 5. Service
cp systemd/x2d-autooff.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now x2d-autooff
journalctl -u x2d-autooff -f
```

### First test (recommended)

1. **Read-only test**: `cd /root && /opt/x2d-printer/venv/bin/python /opt/x2d-printer/x2d-test.py` shows what the printer reports and writes `bambu_report.txt` (serial masked). Printer access data is read from the `config.ini` next to the script; without one it asks for it.
2. **Dry run**: keep `dry_run = true`, do one print and check the log for `TESTMODUS: Würde jetzt Steckdose AUSSCHALTEN`.
3. **Go live**: set `dry_run = false`, `systemctl restart x2d-autooff`.

## Configuration

See [`config.ini.example`](config.ini.example) – every option is commented. After each change: `systemctl restart x2d-autooff`.

### Pushover priorities

Values: `off` = no message for this event (same as `-2`), `-1` = quiet, `0` = normal, `1` = high (also during quiet hours), `2` = emergency (repeats until acknowledged).

| Key | Event | Default |
|---|---|---|
| `prio_finish` | print finished | -1 |
| `prio_off` | plug switched off | -1 |
| `prio_delayed` | switch-off delayed (firmware, AMS drying …) | -1 |
| `prio_pause_user` | paused by user | -1 |
| `prio_testmode` | dry run: would switch off now | -1 |
| `prio_cleanup` | old recordings deleted from the USB stick | -1 |
| `prio_failed` | print failed or cancelled | 0 |
| `prio_pause` | paused because of a problem | 0 |
| `prio_hms` | serious printer error (HMS) | 0 |
| `prio_switch_error` | plug could not be switched | 0 |
| `prio_cert` | printer certificate does not match `tls_fingerprint` | 0 |

`-2` = no message, `-1` = quiet, `0` = normal, `1` = high, `2` = emergency.

## Web interface (optional)

Enable it in `config.ini` (`[web] enabled = true`). It listens on **127.0.0.1 only**. To use it from your LAN, put nginx in front of it – see [`nginx/x2d.conf.example`](nginx/x2d.conf.example) (HTTPS, password, LAN-only):

```bash
# self-signed certificate for your server IP / hostname (not a CA)
IP=192.168.1.40
mkdir -p /etc/nginx/x2d-ssl
openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
  -keyout /etc/nginx/x2d-ssl/x2d.key -out /etc/nginx/x2d-ssl/x2d.crt \
  -subj "/CN=$(hostname)" -extensions v3_req \
  -addext "subjectAltName=IP:$IP,DNS:$(hostname)" -addext "extendedKeyUsage=serverAuth"
chmod 600 /etc/nginx/x2d-ssl/x2d.key

# password
printf 'USER:%s\n' "$(openssl passwd -apr1)" > /etc/nginx/x2d.htpasswd
chown root:www-data /etc/nginx/x2d.htpasswd && chmod 640 /etc/nginx/x2d.htpasswd

cp nginx/x2d.conf.example /etc/nginx/sites-available/x2d   # adjust LAN subnet!
ln -s /etc/nginx/sites-available/x2d /etc/nginx/sites-enabled/x2d
nginx -t && systemctl reload nginx

# firewall: LAN only
ufw allow from 192.168.1.0/24 to any port 444 proto tcp comment 'X2D web interface'
```

**Never forward this port on your router.**

## Recordings

With video recording switched on, the X2D records every print in full on its USB stick (folder `ipcam`), split into parts of about 250 MB (~10 minutes). Bambu Studio cannot show them for the X2D, and the printer never deletes them – they easily add up to tens of gigabytes.

With `[recordings] enabled = true` the service reads the stick over **FTPS** (port 990, user `bblp`, same access code, certificate checked against `tls_fingerprint`):

- **Web interface → Recordings**: one entry per print with date, duration, size and preview image; click it to see the parts, each can be watched in the browser (with seeking). *Play whole print* shows the print as one video: a single timeline across all parts (seeking anywhere), seamless switch between parts, speed 1×–16×, full screen. Nothing is stored on the server – every video is streamed straight from the printer. Timelapses from the `timelapse` folder are listed too.
- **Cleanup**: only the full recordings of the last `keep_recordings` prints stay, older parts (and their preview images) are deleted. Recordings are matched to prints by the print times the service observed itself (stored in `prints.json`), so each entry shows the model name; for older recordings it falls back to the gap between recordings and the shorter last part. Cleanup also runs during a print; the newest prints – including the one being recorded – and anything written in the last 15 minutes are never touched, and the automatic switch-off waits while files are being deleted. Timelapses are never deleted.
- `cleanup_dry_run = true` (default) only logs what would be deleted – check it with `journalctl -u x2d-autooff | grep Aufnahmen`, then set it to `false`.

Note: on the X2D, timelapses are stored in the printer's internal storage, which is not reachable over FTPS. When sending a print from Bambu Studio (icon next to *Timelapse*) or Bambu Handy, *External* can be chosen as timelapse target; if the stick is full, the printer silently falls back to internal storage. Whether the browser can play the recordings depends on their video codec.

### Backup to a NAS

With `[backup] enabled = true` the service additionally copies from the USB stick into `dir` (e.g. a NAS mount):

- `timelapse = true` – timelapses with preview image → `Zeitraffer/2026-12-05_13-40_<model>.mp4`
- `printfiles = true` – print files → `Druckdateien/2026-12-05_12-34_<model>.gcode.3mf` (can be sent to the printer again without slicing)
- `videos = false` – full recordings → `Videos/<date>_<model>/…` (about 1.5 GB per hour of printing; cleanup on the stick then waits until a print is backed up)

Every file is copied once, nothing is ever deleted at the target. The backup only writes if `dir` is on a mounted file system other than `/` – if the NAS is missing (e.g. switched off at night), it waits instead of filling the local disk and only tries again after `retry_hours` (default 3); the check has a time limit, so a sleeping NAS never blocks the service, and everything missed is copied once it is back. Because of `ProtectSystem=strict`, the target must be allowed in the unit: `ReadWritePaths=-/path/to/target`, then `systemctl daemon-reload`. The web interface shows the backup status under *Recordings*.

## Filament database

The service keeps a small SQLite database (`filament.db` in the state directory) of every spool the printer has seen and of every print. Nothing to configure.

<p align="center"><img src="docs/screenshots/filament-en.png" alt="Filament view: loaded spools, stock with remaining amount and traffic light, statistics" width="70%"></p>

- **Bambu spools with RFID chip** are recorded automatically: material, colour, product code, roll size and remaining amount, and where the spool is – in the AMS (with slot), on the shelf (seen before, not loaded now) or empty.
- **Spools without chip** (external spool, third-party filament): choose the roll size (250 / 500 / 750 / 1000 g, default 1000 g) and click *Register new roll*; from then on the usage is subtracted after every print. If a different material or colour is loaded in that slot, the old roll is moved to the shelf automatically.
- **Usage per print** comes from the print file itself (`Metadata/slice_info.config` in the `.gcode.3mf`): grams **and metres** that Bambu Studio calculated for exactly what was sliced and sent – a partial plate counts only what was printed. The file is read at print start, so a later file with the same name cannot mix things up. Cancelled prints count proportionally to their progress. Without the print file, the drop of the AMS reading is used (chip spools only) and the length is derived from the weight (1.75 mm, material density).
- For chip spools the calculation starts from the amount at print start; if the AMS reports clearly less, the AMS value wins – nothing is counted twice.
- **Dashboard**: compact card with the traffic light of the roll with the least left, number of rolls and total weight, rolls below 50 %, and prints / print time / grams / metres for this month, this year and all time. *Open ↗* opens the full view in its own tab (`/filament`).
- **Filament tab**: one row per roll – colour, name, location and last seen, with the settings underneath (roll size, *Edit amount*, *empty*); remaining grams and % plus a **traffic light** on the right (green > 50 %, yellow > 25 %, red below). Search (material, colour, slot) and sorting (location, least/most left, name). *empty* removes a roll from the stock without deleting it – it moves to *Empty rolls* and can be restored. Stock by material and colour. **Statistics** for all time, a year or a month: prints, print time, usage in kg and m/km, usage per month (or per day), by material, by colour, recent prints.
- With `[backup]` enabled, a consistent copy of the database is saved to `Datenbank/filament.db` once a day.

## Error texts

The printer only sends error codes (e.g. `0C00_8005`). The matching texts come from the tables that ship with Bambu Studio. They are licensed under the AGPL-3.0 and are therefore **not included** in this project: the script downloads them itself from Bambu Lab's GitHub repository (`raw.githubusercontent.com/bambulab/BambuStudio/…/resources/hms/`), caches them in `/var/lib/x2d-autooff/` and refreshes them weekly. The table is chosen by the first three characters of the serial number (X2D: `20P`). If the download is not possible, only the codes are shown.

## Security notes

- Runs as an unprivileged system user with systemd sandboxing; only reads the printer. Outgoing internet connections: Pushover (if enabled) and the weekly download of Bambu's error-text tables from GitHub.
- The web interface listens on 127.0.0.1 only; expose it through nginx with HTTPS, a password and a LAN-only allow list. All data shown from the printer is treated as text (no HTML injection).
- Passwords never appear in logs, Pushover messages or the web page.
- **Printer certificate pinning (recommended):** Bambu printers use a self-signed certificate, so it cannot be verified the usual way. On first start the log shows its SHA-256 fingerprint – copy it to `tls_fingerprint` in `config.ini`. Afterwards only that printer is accepted, so a fake device in your LAN cannot trick the script into switching off.
- **Tasmota uses plain HTTP.** Anyone in your LAN who can sniff traffic could see the plug password and switch the plug directly. Keep the plug in a trusted network (or a separate IoT VLAN).

## Notes

- **AMS drying**: the AMS 2 Pro cannot dry on its own – drying stops when the printer is switched off. The script does not switch off while the AMS reports drying (`dry_time > 0`). Verified on a real X2D (drying during a print): switch-off stays locked with *AMS is drying*, and the web interface shows the drying run in the AMS header (filament, temperature, time left).
- **Log**: `journalctl -u x2d-autooff` (timestamps in server time).
- **State file**: `/var/lib/x2d-autooff/state.json` (written twice per print).

## Credits

- Meaning of the printer stage numbers (`stg_cur`) taken from the community project [ha-bambulab](https://github.com/greghesp/ha-bambulab).
- Bambu Lab is a trademark of its respective owner. This project is not affiliated with Bambu Lab.

## License

Copyright (C) 2026 Florian Lamml

This program is free software; you can redistribute it and/or modify it under the terms of the **GNU General Public License** as published by the Free Software Foundation; either **version 2** of the License, or (at your option) any later version. See [LICENSE](LICENSE).

This program is distributed in the hope that it will be useful, but **WITHOUT ANY WARRANTY**; without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
