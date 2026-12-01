# Changelog

All notable changes to this tool are recorded here.

## [1.4.0] - 2026-12-01
### Added
- **Read Scan (read-only)**: unbuffered timed read of the whole physical drive (`\\.\PhysicalDriveN`, admin). Includes existing data, so slow-to-read old data shows up. Same latency analysis and re-reads, with CRC comparison to catch unstable blocks. Aborts after 32 consecutive read errors.
- **Retention test**: "Keep data for retention test" option on the surface test, plus a **Verify Retention** button. The pattern is regenerated from a seed in `retention.json`, and the original per-block read times are stored as the baseline. Reports data age, lost or changed sectors, median read change and blocks more than 2× slower.
- **History** per drive serial in `%LOCALAPPDATA%\usb_drive_health\history\`, with a History tab and per-test trend lines. Each run is compared with the previous run of the same test type.
- **Health score**: GOOD / DEGRADING / WORN / BAD / FAKE with reasons (worst area, p99, trend, retention) in the banner and log.

### Changed
- The test pattern is now derived from a seed (SHAKE-256) instead of `os.urandom`, so it can be regenerated later.
- The surface test asks before deleting existing retention data.
- History is only saved for completed runs, not ones stopped early.

## [1.3.0] - 2026-12-01
### Added
- **Per-block latency profiling**: every 4 MB block's write and read time is recorded.
- **Classification** against a local baseline (segment median of neighbours, capped at 2× global): OK / Slow / Weak / Critical / Bad / Fake. Slowdowns under 5 ms are ignored.
- **Re-read confirmation**: suspect blocks (worst 400 / 10%) are re-read 3×. Glitches are cleared, repeatable slow blocks are confirmed, and data that differs between reads is marked unstable.
- **Pattern analysis**: write-cache (SLC) cliff detection, write-stall count and thermal-drift detection, reported as notes and not counted as wear.
- **Weak-area clustering** (gaps of up to 2 blocks merged) with the worst areas listed.
- **Block map** tab: live colour grid of the drive with hover details (position, latency, × median, re-read times).
- **Speed** tab: write and read MB/s across the drive, plus the slowest block per pixel.
- Third phase bar (**Re-read**). Phase bars are now set per test (Write/Verify/Re-read, Read/Re-read, Verify/Re-read).
- Tabbed bottom area: Log / Block map / Speed / History.

### Changed
- `RawFile` gained `seek()` and a device mode (shared read/write) for raw drive access; flushes only writable handles.
- The window is larger (1060×900) to fit the new views.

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
