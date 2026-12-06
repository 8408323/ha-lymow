# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

<!--
Entries start with the first tagged release. Until then, track changes via the
commit history and pull requests. When cutting a release, move items from
"Unreleased" into a new versioned section.
-->

## [Unreleased]

### Fixed
- Live mower status now comes back by itself after an internet outage. Before, a dropped MQTT connection stayed dead until Home Assistant was restarted, so state only updated through the slower REST poll. The integration now notices the drop, logs one warning and reconnects on the next poll with fresh credentials, retrying until the network is back.
- The mower's device info (serial number and firmware version) is built the way Home Assistant 2026.12 and later expect, so the deprecation warning in the log is gone. The old way stops working in Home Assistant 2027.12. Older versions still work.

## [0.3.4] - 2026-06-28

### Changed
- README screenshots moved below the feature documentation (before the Example dashboard section) so readers see what the integration does before seeing what it looks like.
- Added `docs/SCREENSHOTS.md` with all dashboard views (Settings, Backups, Schedules, RTK diagnostics, integration page); README links to it from the two-screenshot inline preview.

## [0.3.3] - 2026-06-23

### Added
- `examples/dashboard.yaml` — a complete, importable example dashboard (Overview/map, Camera, Drive, Schedules, Backups, Settings, Diagnostics + RTK). Every custom card it uses ships with the integration; README explains how to import it.

## [0.3.2] - 2026-06-23

### Added
- README: example dashboard config for surfacing RTK diagnostics — the App presence / RTK diagnostics toggles plus a "Live RTK detail" card that's hidden (via a `visibility` condition) when RTK diagnostics is off.

## [0.3.1] - 2026-06-23

### Fixed
- The RTK / app-presence poll timer is now stopped when the integration unloads (no leaked callback on reload).
- The **App presence** and **RTK diagnostics** switches refresh each other when their state is restored at startup.

## [0.3.0] - 2026-06-23

First feature release since the initial HACS publish (v0.1.0).

### Added
- **Lovelace map card** — interactive map of zones, no-go zones, channels and the live mower position; start mowing and edit zone boundaries from the card.
- **Zone editing over Wi-Fi** — drag, insert and delete boundary vertices, and merge zones, without the Lymow app.
- **Mowing schedules** — view, create, edit and enable/disable schedules as HA entities.
- **Per-zone settings** — cut-height and path-spacing numbers, plus per-zone enable switches.
- **RTK diagnostics** — detailed GNSS health (location precision, per-band satellite counts and SNR, base-station status, data-error rate, differential age, LoRa bandwidth, antenna gain) as Diagnostic sensors, kept live without the app via the new **App presence** and **RTK diagnostics** switches.
- **Backup maps** — list, restore, rename and delete saved maps, with per-backup preview thumbnails.
- **Live video** — `lymow.start_video_session` opens a Kinesis Video WebRTC session for an external viewer.
- **Bluetooth manual drive** — local BLE remote control via `lymow.ble_drive`.
- Many device-feature switches (theft detection/lock, find-robot, notifications, headlight, …), runtime/config numbers, and connectivity/diagnostic sensors.

### Changed
- RTK sensors regrouped under the Diagnostic category; basic RTK enabled by default, advanced metrics opt-in.

### Fixed
- Lawn-mower activity now reflects PAUSED / ERROR correctly; server-side mow-trail rendering.
- Map-card vertex insert/delete clicks; edit actions unsupported over Wi-Fi are disabled with an explanation.
- RTK diagnostic decode (base-station status and data-error rate were swapped).
