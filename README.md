# USB Drive Health Checker (Windows)

A single-file Tkinter GUI for checking USB flash drives, SD cards and USB SSDs/HDDs.
It uses only the Python standard library, so there's nothing to `pip install`.

## Requirements
- Windows 10 / 11
- Python 3.8+ (from python.org, with Tcl/Tk)
- Optional: [smartmontools](https://www.smartmontools.org/) (`smartctl`) for SMART data on USB SSD/HDD enclosures

## Run
```
python usb_drive_health.py
```
Use the **Restart as Admin** button (or launch from an elevated prompt) for reliability counters and CHKDSK.

## Features

| Button | What it does | Admin? |
|---|---|---|
| **Health Info** | Shows bus type, model, serial, Windows `HealthStatus`/`OperationalStatus`, storage reliability counters (temperature, wear, read/write errors, power-on hours), Windows `disk` events for that disk over the last 30 days (bad blocks, I/O retries, controller errors), and `smartctl` output if it's installed | Counters: yes |
| **Surface / Fake-Capacity Test** | H2testw-style write → read-back → verify of free space, using unbuffered write-through I/O so the Windows cache can't hide errors. Also reports real sequential write/read speeds | No |
| **CHKDSK (read-only)** | Runs `chkdsk X:` with no `/f`, so it reports file-system problems without changing anything | Yes |

### Surface test modes
- **Quick (N MB):** speed test plus a basic integrity check of the first N MB of free space.
- **Full:** keeps writing until Windows reports **disk full**. When a 4 MB write no longer fits, it fills the rest with smaller writes (1 MB down to 512 bytes), so every last free sector gets tested. This is the mode that **detects fake-capacity drives**.

While it runs, separate **Write** and **Verify** progress bars show percent done, bytes, live speed and ETA. The Verify bar also counts bad sectors as they're found.

Each 512-byte sector carries its own absolute offset and a random per-run tag. When verifying:
- **Aliased sectors** (valid tag, wrong offset) mean the drive wraps writes around onto earlier addresses, which is a **counterfeit/fake capacity** drive. The GUI shows how much data actually survived, which approximates the real capacity.
- **Corrupted sectors / read errors** mean failing flash or a bad controller.

Test data goes in `X:\USBHEALTH_TEST\*.usbtest` (1 GiB files, safe for FAT32) and is always deleted afterwards. Existing files are never written. On a fake drive, though, filling it can still corrupt existing data, so **back up first**.

## Safety
- The write test refuses to run on the system drive or on write-protected drives.
- Only USB/removable drives are listed by default. Tick *Show all drives* to see internal disks (read-only checks are fine on those).

## Notes / limitations
- Most USB flash sticks and card readers **don't pass SMART or reliability counters** through. For those, the surface test is the real health check.
- Drives without a partition table ("superfloppy") show up as Removable but without bus/model info.
- A full test of a large, slow stick can take hours. Stop is safe: whatever was already written is still verified, then cleaned up.

## Changelog
See [CHANGELOG.md](CHANGELOG.md).
