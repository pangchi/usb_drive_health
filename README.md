# USB Drive Health Checker (Windows)

A single-file Tkinter GUI (`usb_drive_health.py`) for checking USB flash drives, SD cards
and USB SSDs/HDDs. It uses only the Python standard library, so there's nothing to
`pip install`.

Most USB flash drives don't report SMART data. This tool measures how hard the drive
struggles to read each part of itself instead. Worn NAND needs read-retries and heavy
error correction long before it returns bad data, and that shows up as read latency.

## Requirements
- Windows 10 / 11
- Python 3.8+ (from python.org, with Tcl/Tk)
- Optional: [smartmontools](https://www.smartmontools.org/) (`smartctl`) for SMART data on USB SSD/HDD enclosures

## Run
```
python usb_drive_health.py
```
Use **Restart as Admin** (or an elevated prompt) for the read-only scan, reliability counters and CHKDSK.

## Tests

| Button | What it does | Writes? | Admin? |
|---|---|---|---|
| **Health Info** | Windows health status, reliability counters (temperature, wear, error counts), Windows `disk` events for the last 30 days, `smartctl` output if installed | No | Counters: yes |
| **Surface / Fake-Capacity Test** | Write → verify → re-read of free space with per-block latency analysis. Detects fake capacity, corruption and worn areas | Free space only | No |
| **Read Scan (read-only)** | Times reads across the **whole physical drive**, including existing data, with the same latency analysis | No | Yes |
| **Verify Retention** | Re-checks data kept by an earlier surface test: what changed, and what got slower | No | No |
| **CHKDSK (read-only)** | `chkdsk X:` without `/f` | No | Yes |

### Surface test options
- **Quick (N MB):** tests the first N MB of free space (leaves 16 MB free).
- **Full:** writes until Windows reports disk full, then fills the remainder with smaller writes (1 MB → 512 B). Needed for fake-capacity detection.
- **Keep data for retention test:** leaves the test data plus `retention.json` on the drive (see below).

## How wear is detected

1. **Per-block timing.** Every 4 MB block's write and read time is recorded with unbuffered I/O, so neither the Windows cache nor queueing hides anything.
2. **Baseline per region.** Each block is compared with a local baseline: the median of its 512 MB segment and the neighbouring segments, capped at 2× the drive's overall median. Drives range from 5 to 400 MB/s, so fixed thresholds wouldn't work.

   | Class | Read latency vs baseline | Meaning |
   |---|---|---|
   | OK | < 1.5× | normal |
   | Slow | 1.5–3× | mild ECC effort |
   | Weak | 3–10× | read-retry, worn cells |
   | Critical | > 10× | close to failing |
   | Bad | error / corrupted / unstable | failed |
   | Fake | data from another address | counterfeit capacity |

   Slowdowns of less than 5 ms are ignored (USB/OS jitter).
3. **Re-read confirmation.** Weak and Critical blocks (worst 400, or 10% of the run, whichever is smaller) are re-read 3 times. A block that reads normally again was a glitch and is cleared. One that's slow every time is a real weak area. Different data on re-read marks it **unstable** (Bad).
4. **Pattern analysis.** The cause is identified from the shape of the slowdown, so normal behaviour isn't counted as wear:
   - Write speed drops after N GB and stays low → SLC cache filled up (normal, reported as a note)
   - Isolated long writes → housekeeping stalls (normal)
   - Read speed falls steadily over the whole run → likely thermal throttling (re-test cool)
   - Repeatable slow reads in specific areas → **wear**
5. **Health score**
   - **FAKE**: wrap-around data
   - **BAD**: any read error, corrupted or unstable block, write error, or data lost in a retention check
   - **WORN**: confirmed Weak + Critical blocks over 1%, or 2 or more Critical blocks making up over 0.1%, or over 1% of blocks more than 2× slower after a retention period
   - **DEGRADING**: a few isolated weak blocks, or worse than the last run of the same test (read median down >25%, weak blocks up >0.5 points, p99 doubled), or reads >25% slower after retention
   - **GOOD**: none of the above

   The banner names the worst area (e.g. "12 weak-or-worse blocks at 240 MB–288 MB").

## Retention test
Weak cells slowly leak charge, so data that verified fine today may come back slow or corrupt later.
1. Run a surface test with **Keep data for retention test** ticked.
2. Unplug the drive and store it for hours to days (longer and warmer shows more).
3. Plug it in, select it, press **Verify Retention**.

The data is regenerated from a seed stored in `X:\USBHEALTH_TEST\retention.json`, along with the original per-block read times. The report shows data age, lost sectors and how many blocks got more than 2× slower. Afterwards you can delete the data or keep it for another check.

## Views
- **Log**: full report, including the latency analysis and comparison with the previous run.
- **Block map**: colour grid of the drive (worst class per cell); hover a cell for position, latency, × median and re-read times. Updates live during a test.
- **Speed**: write / read MB/s across the drive, plus the slowest block per pixel. Re-read values are used, so cleared glitches don't show as dips.
- **History**: every completed run for the selected drive, with a trend line per test type.

History is stored per drive serial number in `%LOCALAPPDATA%\usb_drive_health\history\<serial>.json`.
Cheap drives sometimes have a blank or shared serial. Then the model and size are used as the key.

## Safety
- Write tests refuse the system drive and write-protected drives, and only use free space.
- A fake drive can still corrupt existing files when filled: **back up first**.
- The read scan opens `\\.\PhysicalDriveN` read-only.

## Limitations
- Flash drives remap data internally (wear levelling), so a position is a location in the drive's address space, not a fixed physical spot. How many weak areas there are and the trend over time matter more than where they are.
- One cell or data point is a 4 MB block, so very small weak spots get averaged in.
- USB card readers and cheap sticks vary a lot between runs. Compare runs of the same test, on the same port, with the drive at room temperature.

## Changelog
See [CHANGELOG.md](CHANGELOG.md).
