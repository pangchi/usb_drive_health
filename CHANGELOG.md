# Changelog

All notable changes to this tool are recorded here.

## [1.2.0] - 2026-11-29
### Added
- Separate **Write** and **Verify** progress bars for the surface test, each showing percent, bytes done / total, live MB/s and ETA. The Verify bar also shows a running bad-sector count. The overall progress bar and status line are unchanged.
- The Write bar snaps to 100% when the drive fills up or the requested size is reached, and stays put if you press Stop.

### Changed
- Default window size increased to 960×740 to fit the extra bars.

## [1.1.0] - 2026-11-29
### Changed
- **Full** surface test now writes until the disk is actually full instead of stopping 16 MB short. After the first disk-full error, it fills the remaining space with smaller sector-aligned writes (1 MB → 512 B), and that partial tail is verified too.
- Fake-capacity verdict now reports how much data survived (verified OK out of written) instead of the first-error offset, which is often 0 on wrap-around drives.
- The verdict notes when a test filled the drive completely.

### Internal
- `RawFile.write_at()` for writes from an offset in the aligned buffer.
- Verify phase handles a partial last block per file.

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
