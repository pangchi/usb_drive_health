# Changelog

All notable changes to this tool are recorded here.

## [1.0.1] - 2026-11-29
### Changed
- Renamed `usb_health.py` to `usb_drive_health.py`.
- Moved the changelog out of the README into this file.

## [1.0.0] - 2026-11-29
### Added
- Drive list: USB/removable drives with label, file system, size, free space, bus, model and Windows health status; option to show all drives.
- **Health Info**: Windows HealthStatus/OperationalStatus, storage reliability counters, Windows `disk` events over the last 30 days, and optional `smartctl` output.
- **Surface / Fake-Capacity Test**: H2testw-style unbuffered write/verify with per-sector offset tags, detection of wrap-around (fake capacity), and real write/read speeds. Quick and Full modes.
- **CHKDSK (read-only)** with live output.
- "Restart as Admin" button; refuses write tests on the system drive or write-protected drives.
