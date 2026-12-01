"""
USB Drive Health Checker (Windows) - usb_drive_health.py v1.4.0
================================================================
Tkinter GUI, Python standard library only (3.8+).

Features
  * Lists USB / removable drives (bus type, model, serial, Windows health status)
  * Health info: storage reliability counters, Windows disk error events (last 30 days),
    optional smartctl output if smartmontools is installed
  * Surface / fake-capacity test (H2testw-style): unbuffered write -> read -> verify of
    every 512-byte sector, with per-block latency profiling
  * Latency analysis: every 4 MB block is timed and classified against the drive's own
    baseline (OK / Slow / Weak / Critical / Bad); suspect blocks are re-read to
    filter out noise; write-cache cliffs, write stalls and thermal drift are told apart
    from real wear
  * Read-only scan of the whole physical drive (finds old data that reads slowly)
  * Retention test: write and keep a seeded pattern, verify it hours or days later
  * Per-drive history (by serial) with trend comparison and one health score
  * CHKDSK read-only scan

Run as Administrator for the read-only scan, reliability counters and CHKDSK.
"""

import base64
import bisect
import ctypes
import hashlib
import json
import math
import os
import queue
import re
import shutil
import statistics
import struct
import subprocess
import sys
import threading
import time
import zlib
from array import array
from datetime import datetime

import tkinter as tk
from tkinter import ttk, messagebox
from tkinter.scrolledtext import ScrolledText

__version__ = "1.4.0"

IS_WIN = sys.platform == "win32"

APP_TITLE = "USB Drive Health Checker"
SECTOR = 512
BLOCK = 4 * 1024 * 1024            # I/O block (multiple of any sector size)
FILE_BLOCKS = 256                  # 256 x 4 MiB = 1 GiB per test file (FAT32 safe)
TEST_DIR = "USBHEALTH_TEST"
TEST_EXT = ".usbtest"
MARGIN = 16 * 1024 * 1024          # free space left untouched in "quick" mode
CREATE_NO_WINDOW = 0x08000000

DRIVE_TYPES = {0: "Unknown", 1: "NoRoot", 2: "Removable", 3: "Fixed",
               4: "Network", 5: "CD-ROM", 6: "RAMDisk"}


# --------------------------------------------------------------------------- #
#  Win32 helpers (ctypes)
# --------------------------------------------------------------------------- #
if IS_WIN:
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                wintypes.HANDLE]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.WriteFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                              ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    k32.WriteFile.restype = wintypes.BOOL
    k32.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                             ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    k32.ReadFile.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    k32.FlushFileBuffers.restype = wintypes.BOOL
    k32.VirtualAlloc.argtypes = [ctypes.c_void_p, ctypes.c_size_t,
                                 wintypes.DWORD, wintypes.DWORD]
    k32.VirtualAlloc.restype = ctypes.c_void_p
    k32.VirtualFree.argtypes = [ctypes.c_void_p, ctypes.c_size_t, wintypes.DWORD]
    k32.VirtualFree.restype = wintypes.BOOL
    k32.SetFilePointerEx.argtypes = [wintypes.HANDLE, ctypes.c_longlong,
                                     ctypes.c_void_p, wintypes.DWORD]
    k32.SetFilePointerEx.restype = wintypes.BOOL
    k32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    k32.GetDriveTypeW.restype = wintypes.UINT
    k32.GetLogicalDrives.restype = wintypes.DWORD
    k32.GetDiskFreeSpaceExW.argtypes = [wintypes.LPCWSTR,
                                        ctypes.POINTER(ctypes.c_ulonglong),
                                        ctypes.POINTER(ctypes.c_ulonglong),
                                        ctypes.POINTER(ctypes.c_ulonglong)]
    k32.GetDiskFreeSpaceExW.restype = wintypes.BOOL
    k32.GetVolumeInformationW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR,
                                          wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                          ctypes.POINTER(wintypes.DWORD),
                                          ctypes.POINTER(wintypes.DWORD),
                                          wintypes.LPWSTR, wintypes.DWORD]
    k32.GetVolumeInformationW.restype = wintypes.BOOL

    # Don't pop up "Insert a disk" dialogs for empty card readers
    k32.SetErrorMode(0x0001 | 0x8000)

    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    FILE_SHARE_READ = 0x1
    FILE_SHARE_WRITE = 0x2
    CREATE_ALWAYS = 2
    OPEN_EXISTING = 3
    FILE_FLAG_NO_BUFFERING = 0x20000000
    FILE_FLAG_WRITE_THROUGH = 0x80000000
    FILE_FLAG_SEQUENTIAL_SCAN = 0x08000000
    MEM_COMMIT_RESERVE = 0x1000 | 0x2000
    MEM_RELEASE = 0x8000
    PAGE_READWRITE = 0x04
    INVALID_HANDLE = ctypes.c_void_p(-1).value
    ERROR_DISK_FULL = 112
    ERROR_HANDLE_DISK_FULL = 39


class AlignedBuffer:
    """Page-aligned buffer (required by FILE_FLAG_NO_BUFFERING)."""

    def __init__(self, size):
        self.size = size
        self.addr = k32.VirtualAlloc(None, size, MEM_COMMIT_RESERVE, PAGE_READWRITE)
        if not self.addr:
            raise ctypes.WinError(ctypes.get_last_error())

    def load(self, data):
        ctypes.memmove(self.addr, data, len(data))

    def get(self, n):
        return ctypes.string_at(self.addr, n)

    def free(self):
        if self.addr:
            k32.VirtualFree(self.addr, 0, MEM_RELEASE)
            self.addr = None


class RawFile:
    """Unbuffered, write-through file so reads/writes hit the device, not RAM."""

    def __init__(self, path, write, device=False):
        access = GENERIC_WRITE if write else GENERIC_READ
        disp = CREATE_ALWAYS if write else OPEN_EXISTING
        flags = FILE_FLAG_NO_BUFFERING | (FILE_FLAG_WRITE_THROUGH if write
                                          else FILE_FLAG_SEQUENTIAL_SCAN)
        share = FILE_SHARE_READ | (FILE_SHARE_WRITE if device else 0)
        h = k32.CreateFileW(path, access, share, None, disp, flags, None)
        if h is None or h == INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        self.h = h
        self.writable = write

    def seek(self, offset):
        if not k32.SetFilePointerEx(self.h, offset, None, 0):
            err = ctypes.get_last_error()
            raise OSError(err, ctypes.FormatError(err))

    def write(self, buf, n):
        self.write_at(buf, 0, n)

    def write_at(self, buf, offset, n):
        """Write n bytes starting at buf.addr+offset (offset/n sector multiples)."""
        done = wintypes.DWORD(0)
        if not k32.WriteFile(self.h, buf.addr + offset, n, ctypes.byref(done), None):
            err = ctypes.get_last_error()
            raise OSError(err, ctypes.FormatError(err))
        if done.value != n:
            raise OSError(ERROR_DISK_FULL, "Short write (disk full?)")

    def read(self, buf, n):
        done = wintypes.DWORD(0)
        if not k32.ReadFile(self.h, buf.addr, n, ctypes.byref(done), None):
            err = ctypes.get_last_error()
            raise OSError(err, ctypes.FormatError(err))
        return done.value

    def close(self):
        if self.h:
            if self.writable:
                k32.FlushFileBuffers(self.h)
            k32.CloseHandle(self.h)
            self.h = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def is_admin():
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def relaunch_as_admin():
    script = os.path.abspath(sys.argv[0])
    params = " ".join(f'"{a}"' for a in [script] + sys.argv[1:])
    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, None, 1)
    return rc > 32


def volume_info(root):
    """root like 'E:\\' -> (label, fs, total, free) or None if not ready."""
    label = ctypes.create_unicode_buffer(261)
    fs = ctypes.create_unicode_buffer(261)
    if not k32.GetVolumeInformationW(root, label, 261, None, None, None, fs, 261):
        return None
    free = ctypes.c_ulonglong(0)
    total = ctypes.c_ulonglong(0)
    tfree = ctypes.c_ulonglong(0)
    if not k32.GetDiskFreeSpaceExW(root, ctypes.byref(free), ctypes.byref(total),
                                   ctypes.byref(tfree)):
        return label.value, fs.value, 0, 0
    return label.value, fs.value, total.value, free.value


def free_bytes(root):
    v = volume_info(root)
    return v[3] if v else 0


# --------------------------------------------------------------------------- #
#  PowerShell helpers
# --------------------------------------------------------------------------- #
def run_ps(script, timeout=60):
    cmd = ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
           "-Command", script]
    r = subprocess.run(cmd, capture_output=True, timeout=timeout,
                       creationflags=CREATE_NO_WINDOW if IS_WIN else 0)
    return r.stdout.decode("utf-8", "replace").strip()


def ps_json(script, timeout=60):
    out = run_ps("[Console]::OutputEncoding=[Text.Encoding]::UTF8;" + script, timeout)
    if not out:
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


PS_DISK_MAP = r"""
$ErrorActionPreference='SilentlyContinue'
$out = foreach ($p in (Get-Partition | Where-Object { "$($_.DriveLetter)" -match '^[A-Za-z]$' })) {
  $d = Get-Disk -Number $p.DiskNumber
  [pscustomobject]@{
    Letter   = "$($p.DriveLetter)".ToUpper()
    Disk     = $p.DiskNumber
    Bus      = "$($d.BusType)"
    Model    = "$($d.FriendlyName)".Trim()
    Serial   = "$($d.SerialNumber)".Trim()
    Health   = "$($d.HealthStatus)"
    Op       = ($d.OperationalStatus -join ',')
    DiskSize = $d.Size
    ReadOnly = [bool]$d.IsReadOnly
  }
}
ConvertTo-Json -InputObject @($out) -Compress
"""

PS_HEALTH = r"""
$ErrorActionPreference='SilentlyContinue'
$n = __DISK__
$pd = Get-PhysicalDisk | Where-Object { "$($_.DeviceId)" -eq "$n" } | Select-Object -First 1
$rc = $null
if ($pd) { $rc = $pd | Get-StorageReliabilityCounter }
$ev = Get-WinEvent -FilterHashtable @{LogName='System'; ProviderName='disk'; StartTime=(Get-Date).AddDays(-30)} |
      Where-Object { $_.Message -match ("\\Harddisk" + $n + "\\") }
$evc = @{}
foreach ($g in ($ev | Group-Object Id)) { $evc["$($g.Name)"] = $g.Count }
$last = $null
if ($ev) { $last = ($ev | Select-Object -First 1).TimeCreated.ToString('yyyy-MM-dd HH:mm') }
$r = [ordered]@{
  PhysicalDiskFound      = [bool]$pd
  MediaType              = "$($pd.MediaType)"
  HealthStatus           = "$($pd.HealthStatus)"
  OperationalStatus      = ($pd.OperationalStatus -join ',')
  Firmware               = "$($pd.FirmwareVersion)"
  CountersAvailable      = [bool]$rc
  Temperature            = $rc.Temperature
  TemperatureMax         = $rc.TemperatureMax
  Wear                   = $rc.Wear
  PowerOnHours           = $rc.PowerOnHours
  ReadErrorsTotal        = $rc.ReadErrorsTotal
  ReadErrorsUncorrected  = $rc.ReadErrorsUncorrected
  WriteErrorsTotal       = $rc.WriteErrorsTotal
  WriteErrorsUncorrected = $rc.WriteErrorsUncorrected
  StartStopCycleCount    = $rc.StartStopCycleCount
  DiskEvents30d          = $evc
  LastDiskEvent          = $last
}
ConvertTo-Json -InputObject $r -Compress -Depth 3
"""

EVENT_NAMES = {
    "7": "Bad block",
    "11": "Controller error",
    "15": "Device not ready",
    "51": "Paging-operation error",
    "52": "Imminent failure predicted",
    "153": "I/O retried",
    "157": "Surprise removal",
}


def find_smartctl():
    p = shutil.which("smartctl")
    if p:
        return p
    for c in (r"C:\Program Files\smartmontools\bin\smartctl.exe",
              r"C:\Program Files (x86)\smartmontools\bin\smartctl.exe"):
        if os.path.exists(c):
            return c
    return None


# --------------------------------------------------------------------------- #
#  Test pattern
# --------------------------------------------------------------------------- #
class Pattern:
    """Every 512-byte sector starts with (absolute offset, run tag), followed by
    pseudo-random data derived from a seed. A sector that comes back with a valid
    tag but a different offset means the drive mapped two addresses to the same
    flash: the sign of a fake-capacity drive. The seed lets a later session
    regenerate the exact same data (retention test)."""

    STRIDE = SECTOR // 8   # uint64 slots per sector

    def __init__(self, seed=None):
        self.seed = seed or os.urandom(16)
        self.base = hashlib.shake_256(b"usb_drive_health" + self.seed).digest(BLOCK)
        self.tag = int.from_bytes(hashlib.sha256(self.seed).digest()[:8], "little") | 1
        self.tags = array("Q", [self.tag]) * (BLOCK // SECTOR)

    def block(self, index):
        a = array("Q")
        a.frombytes(self.base)
        start = index * BLOCK
        a[0::self.STRIDE] = array("Q", range(start, start + BLOCK, SECTOR))
        a[1::self.STRIDE] = self.tags
        return a.tobytes()


# --------------------------------------------------------------------------- #
#  Per-block statistics and latency analysis
# --------------------------------------------------------------------------- #
# Block status (raw result of the read/verify pass)
ST_OK, ST_MISMATCH, ST_READERR, ST_ALIASED, ST_UNREAD = range(5)

# Block class (what the map shows), ordered from best to worst
(CLS_UNTESTED, CLS_WRITTEN, CLS_OK, CLS_SLOW, CLS_WEAK,
 CLS_CRIT, CLS_BAD, CLS_FAKE) = range(8)
CLS_NAMES = ["Untested", "Written", "OK", "Slow", "Weak", "Critical", "Bad", "Fake"]
CLS_COLORS = ["#ececec", "#bdbdbd", "#43a047", "#c0ca33", "#fb8c00",
              "#e53935", "#6a1b9a", "#212121"]
CLS_HELP = ["not tested", "written, not yet verified", "< 1.5x baseline",
            "1.5-3x baseline (mild ECC effort)", "3-10x baseline (read-retry, worn cells)",
            "> 10x baseline (close to failing)", "read error / corrupted / unstable",
            "data from another address (fake capacity)"]

SEG = 128                 # blocks per baseline segment (512 MB)
MIN_EXTRA_MS = 5.0        # ignore slowdowns smaller than this (USB/OS jitter)
REREAD_ROUNDS = 3
MAX_REREAD = 400          # cap on re-read blocks (worst first)


def mbs(ms):
    """Latency of one full block (ms) -> MB/s."""
    return BLOCK / (ms * 1000.0) if ms and ms > 0 else 0.0


def pct(vals, p):
    if not vals:
        return 0.0
    s = sorted(vals)
    return s[min(len(s) - 1, int(round(p / 100.0 * (len(s) - 1))))]


def cls_of(lat, base):
    """Classify a block latency against its baseline."""
    if lat <= 0 or base <= 0 or lat - base < MIN_EXTRA_MS:
        return CLS_OK
    r = lat / base
    if r < 1.5:
        return CLS_OK
    if r < 3:
        return CLS_SLOW
    if r < 10:
        return CLS_WEAK
    return CLS_CRIT


def baselines(lat, status):
    """Global median plus a local baseline per segment. The local baseline is the
    median of the segment and its neighbours, so a weak cluster smaller than a
    segment can't hide itself, and it is capped at 2x the global median so a
    large slow region still stands out."""
    n = len(lat)
    ok = [lat[i] for i in range(n) if status[i] == ST_OK and lat[i] > 0]
    if not ok:
        return 0.0, []
    gmed = statistics.median(ok)
    segs = []
    for s in range(0, n, SEG):
        v = [lat[i] for i in range(s, min(n, s + SEG)) if status[i] == ST_OK and lat[i] > 0]
        segs.append(statistics.median(v) if len(v) >= 8 else gmed)
    base = [min(statistics.median(segs[max(0, k - 1):k + 2]), 2 * gmed)
            for k in range(len(segs))]
    return gmed, base


class RunStats:
    """Per-block timings for one run. Shared with the GUI (read-only there)."""

    def __init__(self, kind, est_blocks, has_write):
        self.kind = kind                    # surface | scan | retention
        self.est = max(1, int(est_blocks))
        self.has_write = has_write
        self.write_ms = array("f")
        self.read_ms = array("f")
        self.status = bytearray()
        self.crc = array("I")
        self.total = 0
        self.rereads = {}                   # block -> [ms, ...]
        self.unstable = set()
        self.final_cls = None               # set by analyze()
        self.gmed = 0.0
        self.version = 0

    def add_block(self, write_ms=0.0):
        if self.has_write:
            self.write_ms.append(write_ms)
        self.read_ms.append(0.0)
        self.status.append(ST_UNREAD)
        self.crc.append(0)
        self.total += 1
        self.version += 1

    def preallocate(self, n):
        self.read_ms.extend(array("f", [0.0]) * n)
        self.status.extend(bytes([ST_UNREAD]) * n)
        self.crc.extend(array("I", [0]) * n)
        self.total += n
        self.est = max(self.est, self.total)
        self.version += 1

    def set_read(self, i, ms, status, crc=0):
        self.read_ms[i] = ms
        self.crc[i] = crc
        self.status[i] = status
        self.version += 1


def eff_ms(st, i):
    """Block read latency, using the re-read median when the block was re-read."""
    rr = st.rereads.get(i)
    return statistics.median(rr) if rr else st.read_ms[i]


def live_classes(st):
    """Quick classification while a test is still running (global median only)."""
    n = st.total
    step = max(1, n // 2000)
    sample = [st.read_ms[i] for i in range(0, n, step)
              if st.status[i] == ST_OK and st.read_ms[i] > 0]
    med = statistics.median(sample) if sample else 0.0
    st.gmed = med
    out = bytearray(n)
    unread = CLS_WRITTEN if st.has_write else CLS_UNTESTED
    for i in range(n):
        s = st.status[i]
        if s == ST_UNREAD:
            out[i] = unread
        elif s == ST_ALIASED:
            out[i] = CLS_FAKE
        elif s != ST_OK:
            out[i] = CLS_BAD
        else:
            out[i] = cls_of(st.read_ms[i], med) if med else CLS_OK
    return out


def find_cliff(speeds):
    """Sustained write-speed drop (e.g. SLC cache exhausted). Returns
    (index, speed_before, speed_after) or None."""
    m = len(speeds)
    if m < 40:
        return None
    w = max(8, m // 50)
    head = statistics.median(speeds[1:max(w + 1, m // 10)])
    if head <= 0:
        return None
    for i in range(w, m - w, max(1, w // 4)):
        if statistics.median(speeds[i:i + w]) < 0.6 * head:
            tail = statistics.median(speeds[i:])
            if tail < 0.65 * head:
                return i, head, tail
    return None


def analyze(st):
    """Final classification + metrics. Uses re-read results to separate real
    weak blocks (slow every time) from one-off glitches."""
    n = st.total
    lat = st.read_ms[:n]
    status = bytes(st.status[:n])
    gmed, base = baselines(lat, status)
    cls = bytearray(n)
    cnt = dict(ok=0, slow=0, weak=0, crit=0, bad=0, fake=0, unread=0,
               transient=0, unconfirmed=0)
    key = {CLS_OK: "ok", CLS_SLOW: "slow", CLS_WEAK: "weak", CLS_CRIT: "crit"}
    worst_ratio = [0.0] * n
    for i in range(n):
        s = status[i]
        if s == ST_UNREAD:
            cls[i] = CLS_UNTESTED
            cnt["unread"] += 1
            continue
        if s == ST_ALIASED:
            cls[i] = CLS_FAKE
            cnt["fake"] += 1
            continue
        if s != ST_OK or i in st.unstable:
            cls[i] = CLS_BAD
            cnt["bad"] += 1
            continue
        l = lat[i]
        b = base[i // SEG] if base else 0.0
        c = cls_of(l, b)
        rr = st.rereads.get(i)
        if c >= CLS_WEAK:
            if rr:
                l2 = statistics.median(rr)
                c2 = cls_of(l2, b)
                if c2 < CLS_WEAK:
                    cnt["transient"] += 1
                c, l = c2, l2
            else:
                cnt["unconfirmed"] += 1
        if b > 0 and l > 0:
            worst_ratio[i] = l / b
        cls[i] = c
        cnt[key[c]] += 1

    tested = n - cnt["unread"]
    ok_lat = [lat[i] for i in range(n) if status[i] == ST_OK and lat[i] > 0]
    # Effective latency: the re-read median replaces a first read that was a glitch
    eff_lat = [statistics.median(st.rereads[i]) if i in st.rereads else lat[i]
               for i in range(n) if status[i] == ST_OK and lat[i] > 0]
    A = dict(kind=st.kind, n=n, tested_blocks=tested, cnt=cnt, gmed=gmed,
             read_mbs=mbs(gmed),
             p99x=(pct(eff_lat, 99) / gmed) if gmed else 0.0,
             p999x=(pct(eff_lat, 99.9) / gmed) if gmed else 0.0,
             reread_blocks=len(st.rereads), notes=[], ratio=worst_ratio)
    A["pct"] = {k: (cnt[k] / tested * 100.0 if tested else 0.0)
                for k in ("ok", "slow", "weak", "crit", "bad", "fake")}

    # Clusters of weak/critical/bad blocks (gaps of up to 2 blocks are merged)
    clusters = []
    i = 0
    while i < n:
        if CLS_WEAK <= cls[i] <= CLS_BAD:
            start = end = i
            count, worst = 0, cls[i]
            j = i
            while j < n and j - end <= 3:
                if CLS_WEAK <= cls[j] <= CLS_BAD:
                    end = j
                    count += 1
                    worst = max(worst, cls[j])
                j += 1
            clusters.append((start, end, count, worst))
            i = end + 1
        else:
            i += 1
    clusters.sort(key=lambda c: (-c[2], c[0]))
    A["clusters"] = clusters[:5]
    A["n_clusters"] = len(clusters)

    # Write-side patterns: cache cliff and stalls (normal, not wear)
    if st.has_write:
        w = list(st.write_ms[:n])
        speeds = [mbs(x) for x in w if x > 0]
        wfull = [x for x in w if x > 0]
        A["write_mbs"] = statistics.median(speeds) if speeds else 0.0
        if wfull:
            wmed = statistics.median(wfull)
            stalls = sum(1 for x in wfull if x > 10 * wmed)
            A["write_stalls"] = stalls
            if stalls:
                A["notes"].append(f"{stalls} write stall(s) over 10x the median write time. "
                                  "Usually the drive's internal housekeeping; not wear by itself.")
        cl = find_cliff(speeds)
        if cl:
            idx, before, after = cl
            A["cliff"] = dict(at=idx * BLOCK, before=before, after=after)
            A["notes"].append(f"Write speed dropped from {before:.1f} to {after:.1f} MB/s after "
                              f"~{fmt_size(idx * BLOCK)} written and stayed there. Typical of "
                              "the fast SLC cache filling up; normal, not wear.")
    else:
        A["write_mbs"] = 0.0

    # Read drift over time (reads happen in block order): thermal throttling?
    if len(ok_lat) >= 100:
        k = len(ok_lat) // 10
        dec = [statistics.median(ok_lat[j * k:(j + 1) * k]) for j in range(10)]
        rising = sum(1 for j in range(9) if dec[j + 1] >= dec[j] * 0.98)
        if dec[-1] > 1.5 * dec[0] and rising >= 7:
            A["drift"] = (mbs(dec[0]), mbs(dec[-1]))
            A["notes"].append(f"Read speed fell steadily during the run ({mbs(dec[0]):.1f} -> "
                              f"{mbs(dec[-1]):.1f} MB/s), not in one place. Likely thermal "
                              "throttling; let the drive cool and re-test before judging wear.")

    st.final_cls = cls
    st.gmed = gmed
    st.version += 1
    return A


# --------------------------------------------------------------------------- #
#  Health score
# --------------------------------------------------------------------------- #
LEVEL_ORDER = {"GOOD": 0, "DEGRADING": 1, "WORN": 2, "BAD": 3, "FAKE": 4}
LEVEL_STYLE = {"GOOD": ("✔", "ok"), "DEGRADING": ("⚠", "warn"), "WORN": ("⚠", "bad"),
               "BAD": ("✖", "bad"), "FAKE": ("✖", "bad")}


def cluster_text(c):
    start, end, count, worst = c
    return (f"{count} {CLS_NAMES[worst].lower()}-or-worse block(s) at "
            f"{fmt_gb(start * BLOCK)}-{fmt_gb((end + 1) * BLOCK)}")


def assess(A, prev=None, extra=None):
    """Combine analysis, errors, retention and history into one level + reasons."""
    level = "GOOD"
    reasons = []

    def bump(lv, why):
        nonlocal level
        if LEVEL_ORDER[lv] > LEVEL_ORDER[level]:
            level = lv
        reasons.append(why)

    extra = extra or {}
    c = A["cnt"]
    tested = max(1, A["tested_blocks"])
    if c["fake"]:
        bump("FAKE", f"{c['fake']} blocks returned data written to another address "
                     "(fake capacity)")
    if c["bad"]:
        bump("BAD", f"{c['bad']} bad block(s): read errors, corrupted or unstable data")
    if extra.get("write_error"):
        bump("BAD", f"write error: {extra['write_error']}")

    wc = c["weak"] + c["crit"]
    weak_pct = wc / tested * 100.0
    crit_pct = c["crit"] / tested * 100.0
    if weak_pct > 1.0 or (c["crit"] >= 2 and crit_pct > 0.1):
        bump("WORN", f"{wc} weak/critical blocks ({weak_pct:.2f}%) read slowly every time")
    elif wc:
        bump("DEGRADING", f"{wc} isolated weak/critical block(s). Keep an eye on it")
    if wc and A["clusters"]:
        reasons.append("worst area: " + cluster_text(A["clusters"][0]))
    if wc and A["gmed"]:
        reasons.append(f"read p99 = {A['p99x']:.1f}x median")

    ret = A.get("retention")
    if ret:
        if ret["slowed_pct"] > 1.0:
            bump("WORN", f"{ret['slowed_pct']:.1f}% of blocks read >2x slower after "
                         f"{ret['age_h']:.1f} h: cells are losing charge")
        elif ret["med_change"] > 1.25:
            bump("DEGRADING", f"median read {ret['med_change']:.2f}x slower than when written "
                              f"{ret['age_h']:.1f} h ago")

    if prev:
        pr = prev.get("read_mbs") or 0
        if pr and A["read_mbs"] and A["read_mbs"] < 0.75 * pr:
            bump("DEGRADING", f"read median {A['read_mbs']:.1f} MB/s vs {pr:.1f} MB/s on "
                              f"{prev.get('date', '?')[:10]} ({(A['read_mbs'] / pr - 1) * 100:+.0f}%)")
        pw = prev.get("pct_weak", 0.0)
        if weak_pct - pw > 0.5:
            bump("DEGRADING", f"weak blocks {pw:.2f}% -> {weak_pct:.2f}% since "
                              f"{prev.get('date', '?')[:10]}")
        pp = prev.get("p99x") or 0
        if pp and A["p99x"] > 2 * pp and A["p99x"] > 2:
            bump("DEGRADING", f"read p99 {pp:.1f}x -> {A['p99x']:.1f}x median since "
                              f"{prev.get('date', '?')[:10]}")
    if not reasons:
        reasons.append("no slow, weak or bad blocks found")
    return level, reasons


def summary_of(A, level, drv, tested_bytes):
    return dict(
        date=datetime.now().isoformat(timespec="seconds"),
        kind=A["kind"], letter=drv.get("letter"), model=drv.get("model"),
        tested=tested_bytes,
        write_mbs=round(A.get("write_mbs", 0.0), 2),
        read_mbs=round(A["read_mbs"], 2),
        p99x=round(A["p99x"], 2),
        pct_slow=round(A["pct"]["slow"], 3),
        pct_weak=round(A["pct"]["weak"] + A["pct"]["crit"], 3),
        pct_crit=round(A["pct"]["crit"], 3),
        bad=A["cnt"]["bad"], fake=A["cnt"]["fake"] > 0,
        transient=A["cnt"]["transient"], level=level,
    )


def report_lines(A):
    c, p = A["cnt"], A["pct"]
    L = ["--- Latency analysis ---",
         f"Tested: {fmt_size(A.get('tested_bytes') or A['tested_blocks'] * BLOCK)} "
         f"({A['tested_blocks']} blocks of 4 MB)"]
    if A["gmed"]:
        L.append(f"Read:  median {A['read_mbs']:.1f} MB/s, p99 = {A['p99x']:.1f}x median, "
                 f"p99.9 = {A['p999x']:.1f}x")
    if A.get("write_mbs"):
        L.append(f"Write: median {A['write_mbs']:.1f} MB/s"
                 + (f", {A.get('write_stalls', 0)} stall(s)" if A.get("write_stalls") else ""))
    L.append(f"Blocks: OK {c['ok']} ({p['ok']:.1f}%) | Slow {c['slow']} ({p['slow']:.2f}%) | "
             f"Weak {c['weak']} ({p['weak']:.2f}%) | Critical {c['crit']} ({p['crit']:.2f}%) | "
             f"Bad {c['bad']} | Fake {c['fake']}")
    if A["reread_blocks"]:
        L.append(f"Re-read: {A['reread_blocks']} suspect block(s) re-read {REREAD_ROUNDS}x; "
                 f"{c['transient']} were one-off glitches and were cleared")
    if c["unconfirmed"]:
        L.append(f"  {c['unconfirmed']} slow block(s) could not be re-read (cap or stopped); "
                 "counted as measured")
    for cl in A["clusters"]:
        L.append("Area: " + cluster_text(cl))
    if A["n_clusters"] > len(A["clusters"]):
        L.append(f"  ... and {A['n_clusters'] - len(A['clusters'])} more area(s)")
    ret = A.get("retention")
    if ret:
        L.append(f"Retention: data age {ret['age_h']:.1f} h, median read {ret['med_change']:.2f}x "
                 f"vs when written, {ret['slowed']} block(s) ({ret['slowed_pct']:.2f}%) >2x slower")
    for note in A["notes"]:
        L.append("Note: " + note)
    return L


# --------------------------------------------------------------------------- #
#  History (per drive serial)
# --------------------------------------------------------------------------- #
HIST_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
                        "usb_drive_health", "history")


def drive_key(drv):
    serial = (drv.get("serial") or "").strip()
    if serial:
        key = serial
    elif drv.get("model"):
        key = f"{drv['model']}_{drv.get('disk_size') or drv.get('total') or ''}"
    else:
        key = f"drive_{drv.get('letter', 'X')}"
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", key)[:80]


def load_history(key):
    try:
        with open(os.path.join(HIST_DIR, key + ".json"), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def save_history(key, entry):
    hist = load_history(key)
    hist.append(entry)
    try:
        os.makedirs(HIST_DIR, exist_ok=True)
        tmp = os.path.join(HIST_DIR, key + ".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(hist[-200:], f, indent=1)
        os.replace(tmp, os.path.join(HIST_DIR, key + ".json"))
    except OSError:
        pass


def last_run(key, kind):
    for e in reversed(load_history(key)):
        if e.get("kind") == kind:
            return e
    return None


# --------------------------------------------------------------------------- #
#  Block readers used by the re-read pass
# --------------------------------------------------------------------------- #
class FileBlocks:
    """Maps block numbers onto the test files ((path, first_block, nbytes) list)."""

    def __init__(self, files):
        self.files = sorted(files, key=lambda f: f[1])
        self.firsts = [f[1] for f in self.files]

    def read(self, buf, blk):
        idx = bisect.bisect_right(self.firsts, blk) - 1
        path, first, nbytes = self.files[idx]
        off = (blk - first) * BLOCK
        want = min(BLOCK, nbytes - off)
        with RawFile(path, write=False) as fh:
            fh.seek(off)
            t0 = time.perf_counter()
            n = fh.read(buf, want)
            dt = time.perf_counter() - t0
        return (dt * 1000.0 if want == BLOCK else 0.0), buf.get(n)


class DeviceBlocks:
    def __init__(self, fh, size):
        self.fh = fh
        self.size = size

    def read(self, buf, blk):
        off = blk * BLOCK
        want = min(BLOCK, self.size - off)
        want -= want % 4096
        self.fh.seek(off)
        t0 = time.perf_counter()
        n = self.fh.read(buf, want)
        dt = time.perf_counter() - t0
        return (dt * 1000.0 if want == BLOCK else 0.0), buf.get(n)


RETENTION_FILE = "retention.json"


# --------------------------------------------------------------------------- #
#  Workers (run in background threads, talk to GUI through a queue)
# --------------------------------------------------------------------------- #
class Worker:
    TAIL_CHUNKS = (1024 * 1024, 256 * 1024, 64 * 1024, 16 * 1024, 4096, 512)

    def __init__(self, q):
        self.q = q
        self.stop = threading.Event()
        self.proc = None
        self.titles = []
        self.spans = []

    def log(self, msg):
        self.q.put(("log", msg))

    def progress(self, frac, text):
        self.q.put(("progress", frac, text))

    def setup_bars(self, titles, weights=None):
        """Phase bars for this run, e.g. ['Write', 'Verify', 'Re-read']."""
        self.titles = titles
        weights = weights or [1.0] * len(titles)
        tot = sum(weights) or 1.0
        self.spans, acc = [], 0.0
        for w in weights:
            self.spans.append((acc / tot, (acc + w) / tot))
            acc += w
        self.q.put(("bars", list(titles)))

    def bar(self, idx, frac, detail):
        self.q.put(("bar", idx, frac, detail))
        if idx < len(self.spans):
            a, b = self.spans[idx]
            self.progress(a + (b - a) * min(1.0, frac), f"{self.titles[idx]}: {detail.strip()}")

    @staticmethod
    def _is_full(e):
        code = getattr(e, "winerror", None) or getattr(e, "errno", None)
        return code in (ERROR_DISK_FULL, ERROR_HANDLE_DISK_FULL)

    # ---- shared passes -------------------------------------------------------
    def _verify_files(self, files, pat, st, res, buf, bar_idx):
        """Read back every test file, verify the pattern and time every block."""
        total = sum(f[2] for f in files)
        io_time = 0.0
        checked = 0
        last_ui = 0.0
        for path, first, nbytes in files:
            if self.stop.is_set():
                break
            try:
                fh = RawFile(path, write=False)
            except OSError as e:
                res["read_errors"] += 1
                self.log(f"Cannot open {path}: {e}")
                for b in range(first, first + math.ceil(nbytes / BLOCK)):
                    st.set_read(b, 0.0, ST_READERR)
                checked += nbytes
                continue
            with fh:
                pos = 0
                while pos < nbytes and not self.stop.is_set():
                    bi = first + pos // BLOCK
                    want = min(BLOCK, nbytes - pos)
                    t0 = time.perf_counter()
                    try:
                        n = fh.read(buf, want)
                    except OSError as e:
                        res["read_errors"] += 1
                        st.set_read(bi, 0.0, ST_READERR)
                        if res["first_bad"] is None:
                            res["first_bad"] = bi * BLOCK
                        self.log(f"READ ERROR at {fmt_size(bi * BLOCK)}: {e}")
                        pos += want
                        checked += want
                        try:
                            fh.seek(pos)
                        except OSError:
                            break
                        continue
                    dt = time.perf_counter() - t0
                    io_time += dt
                    got = buf.get(n)
                    exp = pat.block(bi)[:want]
                    ms = dt * 1000.0 if want == BLOCK else 0.0
                    if got != exp:
                        aliased = self._diagnose(got, exp, bi, pat, res)
                        st.set_read(bi, ms, ST_ALIASED if aliased else ST_MISMATCH)
                    else:
                        res["verified"] += want
                        st.set_read(bi, ms, ST_OK)
                    pos += want
                    checked += want
                    now = time.perf_counter()
                    if now - last_ui > 0.25:
                        last_ui = now
                        self._verify_ui(bar_idx, checked, total, io_time, res)
        res["read_speed"] = checked / io_time / 1e6 if io_time else 0.0
        self._verify_ui(bar_idx, checked, total, io_time, res, final=True)
        return checked

    def _verify_ui(self, idx, checked, total, io_time, res, final=False):
        frac = checked / max(total, 1)
        spd = checked / io_time / 1e6 if io_time else 0.0
        eta = (total - checked) / (spd * 1e6) if spd and not final else 0
        self.bar(idx, frac, f"{frac * 100:5.1f}%   {fmt_size(checked)} / {fmt_size(total)}   "
                            f"{spd:.1f} MB/s" + ("" if final else f"   ETA {fmt_eta(eta)}")
                            + f"   bad: {res['bad_sectors'] + res['read_errors']}")

    def _reread(self, st, reader, buf, bar_idx, expect=None):
        """Re-read the slowest blocks a few times. Blocks that are slow every time
        are real weak areas; ones that read normally were one-off glitches."""
        n = st.total
        gmed, base = baselines(st.read_ms[:n], st.status[:n])
        cand = []
        for i in range(n):
            if st.status[i] == ST_OK and st.read_ms[i] > 0 and base:
                b = base[i // SEG]
                if cls_of(st.read_ms[i], b) >= CLS_WEAK:
                    cand.append((st.read_ms[i] / b, i))
        if not cand:
            self.bar(bar_idx, 1.0, "no suspect blocks, nothing to re-read")
            return
        cand.sort(reverse=True)
        cap = max(16, min(MAX_REREAD, n // 10))
        sel = sorted(i for _, i in cand[:cap])
        self.log(f"Re-reading {len(sel)} suspect block(s) {REREAD_ROUNDS}x"
                 + (f" (worst {cap} of {len(cand)})" if len(cand) > cap else "") + " ...")
        total = len(sel) * REREAD_ROUNDS
        done = 0
        last_ui = 0.0
        for _ in range(REREAD_ROUNDS):
            for i in sel:
                if self.stop.is_set():
                    self.log("Re-read stopped by user.")
                    return
                try:
                    ms, data = reader.read(buf, i)
                except OSError as e:
                    st.unstable.add(i)
                    self.log(f"Re-read ERROR at {fmt_size(i * BLOCK)}: {e}")
                    done += 1
                    continue
                if ms > 0:
                    st.rereads.setdefault(i, []).append(ms)
                if expect is not None:
                    if data != expect(i)[:len(data)]:
                        st.unstable.add(i)
                elif zlib.crc32(data) != st.crc[i]:
                    st.unstable.add(i)
                st.version += 1
                done += 1
                now = time.perf_counter()
                if now - last_ui > 0.25:
                    last_ui = now
                    self.bar(bar_idx, done / total,
                             f"{done / total * 100:5.1f}%   {done} / {total} reads   "
                             f"unstable: {len(st.unstable)}")
        self.bar(bar_idx, 1.0, f"100.0%   {total} reads   unstable: {len(st.unstable)}")
        if st.unstable:
            self.log(f"{len(st.unstable)} block(s) returned different data on re-read "
                     "(unstable cells).")

    def _finish_analysis(self, st, drv, res, tested_bytes, extra_fn=None):
        A = analyze(st)
        A["tested_bytes"] = tested_bytes
        if extra_fn:
            extra_fn(A)
        key = drive_key(drv)
        prev = last_run(key, st.kind)
        level, reasons = assess(A, prev, res)
        for line in report_lines(A):
            self.log(line)
        if prev:
            self.log(f"vs previous {st.kind} run ({prev.get('date', '?')[:16]}): read "
                     f"{prev.get('read_mbs', 0):.1f} -> {A['read_mbs']:.1f} MB/s, weak "
                     f"{prev.get('pct_weak', 0):.2f}% -> "
                     f"{A['pct']['weak'] + A['pct']['crit']:.2f}%, level {prev.get('level')}")
        self.log(f">>> {level}: " + "; ".join(reasons))
        if tested_bytes and not res.get("aborted"):
            save_history(key, summary_of(A, level, drv, tested_bytes))
        elif res.get("aborted"):
            self.log("(Run was stopped early, so it was not saved to history.)")
        res.update(analysis=A, level=level, reasons=reasons, history_key=key)
        return res

    # ---- surface / fake capacity ---------------------------------------------
    def surface_test(self, drv, size_bytes, fill=False, keep=False):
        """Write -> verify -> re-read. fill=True writes until the disk is full
        (size_bytes is then only the estimate for progress). keep=True leaves the
        data on the drive for a later retention check."""
        letter = drv["letter"]
        root = f"{letter}:\\"
        folder = os.path.join(root, TEST_DIR)
        res = dict(drive=letter, requested=size_bytes, written=0, verified=0,
                   bad_sectors=0, aliased=0, first_bad=None, write_error=None,
                   read_errors=0, write_speed=0.0, read_speed=0.0, aborted=False,
                   disk_full=False, kept=False)
        buf = None
        files = []                       # (path, first_block, nbytes)
        st = RunStats("surface", max(1, size_bytes // BLOCK), has_write=True)
        self.q.put(("stats", st))
        self.setup_bars(["Write", "Verify", "Re-read"], [0.45, 0.45, 0.1])
        completed = False
        try:
            os.makedirs(folder, exist_ok=True)
            for f in os.listdir(folder):
                if f.endswith(TEST_EXT) or f == RETENTION_FILE:
                    os.remove(os.path.join(folder, f))

            limit = None if fill else size_bytes // BLOCK      # blocks, None = until full
            est_total = max(size_bytes, BLOCK)
            if limit is not None and limit <= 0:
                self.log("Not enough free space to test.")
                return res
            pat = Pattern()
            buf = AlignedBuffer(BLOCK)
            if fill:
                self.log(f"Writing test data to {folder} until the disk is full "
                         f"(about {fmt_size(est_total)}) ...")
            else:
                self.log(f"Writing {fmt_size(limit * BLOCK)} of test data to {folder} ...")

            # ---------------- WRITE ----------------
            io_time = 0.0
            written = 0
            last_ui = 0.0
            t_start = time.perf_counter()
            fidx = 0
            stop_writing = False

            def ui(force=False, final=False):
                nonlocal last_ui
                now = time.perf_counter()
                if force or now - last_ui > 0.25:
                    last_ui = now
                    tot = max(est_total, written)
                    frac = 1.0 if final else min(1.0, written / tot)
                    spd = written / io_time / 1e6 if io_time else 0
                    eta = (tot - written) / (spd * 1e6) if spd else 0
                    self.bar(0, frac,
                             f"{frac * 100:5.1f}%   {fmt_size(written)} / "
                             f"{'~' if fill and not final else ''}"
                             f"{fmt_size(written if final else tot)}   {spd:.1f} MB/s"
                             + ("" if final else f"   ETA {fmt_eta(eta)}"))

            while not stop_writing and not self.stop.is_set():
                if limit is not None and written // BLOCK >= limit:
                    break
                first_block = written // BLOCK
                path = os.path.join(folder, f"{fidx:04d}{TEST_EXT}")
                fbytes = 0
                try:
                    fh = RawFile(path, write=True)
                except OSError as e:
                    if self._is_full(e):
                        res["disk_full"] = True
                    else:
                        res["write_error"] = f"Cannot create test file: {e}"
                        self.log(f"WRITE ERROR: {res['write_error']}")
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                    break
                with fh:
                    for i in range(FILE_BLOCKS):
                        if self.stop.is_set():
                            break
                        if limit is not None and first_block + i >= limit:
                            break
                        buf.load(pat.block(first_block + i))
                        try:
                            t0 = time.perf_counter()
                            fh.write(buf, BLOCK)
                            dt = time.perf_counter() - t0
                            io_time += dt
                            fbytes += BLOCK
                            written += BLOCK
                            st.add_block(dt * 1000.0)
                            ui()
                        except OSError as e:
                            if not self._is_full(e):
                                res["write_error"] = f"{e} at offset {fmt_size(written)}"
                                self.log(f"WRITE ERROR: {res['write_error']}")
                                stop_writing = True
                                break
                            # Disk full: fill the remaining space with smaller chunks
                            res["disk_full"] = True
                            stop_writing = True
                            part = 0
                            for chunk in self.TAIL_CHUNKS:
                                while part + chunk <= BLOCK:
                                    try:
                                        t0 = time.perf_counter()
                                        fh.write_at(buf, part, chunk)
                                        io_time += time.perf_counter() - t0
                                        part += chunk
                                    except OSError:
                                        break
                            if part:
                                fbytes += part
                                written += part
                                st.add_block(0.0)
                            break
                if fbytes:
                    files.append((path, first_block, fbytes))
                else:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                fidx += 1

            completed = res["disk_full"] or (limit is not None and written >= limit * BLOCK)
            ui(force=True, final=completed and not self.stop.is_set())
            st.est = max(st.total, 1)
            res["written"] = written
            res["write_speed"] = written / io_time / 1e6 if io_time else 0
            full_note = "  [disk full]" if res["disk_full"] else ""
            self.log(f"Write done: {fmt_size(written)} at {res['write_speed']:.1f} MB/s "
                     f"(elapsed {fmt_eta(time.perf_counter() - t_start)}){full_note}")
            if self.stop.is_set():
                res["aborted"] = True
                self.log("Stopped by user. Verifying what was written ...")
                self.stop.clear()

            # ---------------- VERIFY ----------------
            checked = self._verify_files(files, pat, st, res, buf, 1)
            self.log(f"Verify done: {fmt_size(checked)} read at {res['read_speed']:.1f} MB/s")

            # ---------------- RE-READ ----------------
            if not self.stop.is_set():
                self._reread(st, FileBlocks(files), buf, 2, expect=pat.block)
            if self.stop.is_set():
                res["aborted"] = True

            self._finish_analysis(st, drv, res, written)

            # ---------------- RETENTION (keep) ----------------
            if keep and completed and not res["aborted"] and files:
                meta = dict(version=__version__, seed=pat.seed.hex(), created=time.time(),
                            created_iso=datetime.now().isoformat(timespec="seconds"),
                            key=drive_key(drv), model=drv.get("model"), written=written,
                            block=BLOCK,
                            files=[[os.path.basename(p), f, nb] for p, f, nb in files],
                            baseline=base64.b64encode(st.read_ms[:st.total].tobytes()).decode())
                with open(os.path.join(folder, RETENTION_FILE), "w", encoding="utf-8") as f:
                    json.dump(meta, f)
                res["kept"] = True
                self.log(f"Test data kept on {letter}: for the retention check. Unplug the "
                         "drive, store it for a while (hours to days), then plug it back in "
                         "and press 'Verify Retention'.")
        except Exception as e:
            res["write_error"] = res["write_error"] or str(e)
            self.log(f"ERROR: {e}")
        finally:
            if buf:
                buf.free()
            if not res.get("kept"):
                for path, _, _ in files:
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                try:
                    os.rmdir(folder)
                except OSError:
                    pass
                self.log("Test files removed.")
        if "analysis" not in res:
            res.update(analysis=None, level="BAD", reasons=[res["write_error"] or "test failed"])
        return res

    def _diagnose(self, got, exp, bi, pat, res):
        bad = aliased = 0
        base = bi * BLOCK
        for s in range(0, len(exp), SECTOR):
            if got[s:s + SECTOR] != exp[s:s + SECTOR]:
                bad += 1
                if len(got) >= s + 16:
                    off, tag = struct.unpack_from("<QQ", got, s)
                    if tag == pat.tag and off != base + s:
                        aliased += 1
                if res["first_bad"] is None:
                    res["first_bad"] = base + s
        res["bad_sectors"] += bad
        res["aliased"] += aliased
        res["verified"] += len(exp) - bad * SECTOR
        if res["bad_sectors"] == bad:       # first corrupt block -> log detail
            kind = "data from another address (wrap-around)" if aliased else "corrupted data"
            self.log(f"MISMATCH at {fmt_size(base)}: {bad} bad sectors, {kind}")
        return aliased

    # ---- retention verify ----------------------------------------------------
    def retention_verify(self, drv):
        letter = drv["letter"]
        folder = os.path.join(f"{letter}:\\", TEST_DIR)
        res = dict(drive=letter, verified=0, bad_sectors=0, aliased=0, first_bad=None,
                   write_error=None, read_errors=0, read_speed=0.0, aborted=False)
        try:
            with open(os.path.join(folder, RETENTION_FILE), encoding="utf-8") as f:
                meta = json.load(f)
        except (OSError, ValueError) as e:
            self.log(f"No retention data on {letter}: ({e}). Run a surface test with "
                     "'Keep data for retention test' ticked first.")
            res.update(analysis=None, level=None, reasons=[])
            return res
        if meta.get("block") != BLOCK:
            self.log("Retention data was written with a different block size; cannot verify.")
            res.update(analysis=None, level=None, reasons=[])
            return res
        age_h = (time.time() - meta["created"]) / 3600.0
        if meta.get("key") and meta["key"] != drive_key(drv):
            self.log(f"Note: retention data was written on drive '{meta['key']}', this drive "
                     f"is '{drive_key(drv)}'.")
        self.log(f"Retention data written {meta.get('created_iso')} ({age_h:.1f} h ago), "
                 f"{fmt_size(meta['written'])}.")
        pat = Pattern(bytes.fromhex(meta["seed"]))
        files = [(os.path.join(folder, name), first, nb) for name, first, nb in meta["files"]]
        nblocks = math.ceil(meta["written"] / BLOCK)
        st = RunStats("retention", nblocks, has_write=False)
        st.preallocate(nblocks)
        self.q.put(("stats", st))
        self.setup_bars(["Verify", "Re-read"], [0.85, 0.15])
        baseline = array("f")
        baseline.frombytes(base64.b64decode(meta["baseline"]))
        buf = AlignedBuffer(BLOCK)
        try:
            checked = self._verify_files(files, pat, st, res, buf, 0)
            self.log(f"Verify done: {fmt_size(checked)} read at {res['read_speed']:.1f} MB/s")
            if not self.stop.is_set():
                self._reread(st, FileBlocks(files), buf, 1, expect=pat.block)
            res["aborted"] = self.stop.is_set()

            def add_retention(A):
                cur, old, slowed = [], [], 0
                for i in range(min(st.total, len(baseline))):
                    if st.status[i] != ST_OK or st.read_ms[i] <= 0 or baseline[i] <= 0:
                        continue
                    l = st.read_ms[i]
                    rr = st.rereads.get(i)
                    if rr:
                        l = statistics.median(rr)
                    cur.append(st.read_ms[i])
                    old.append(baseline[i])
                    if l > 2 * baseline[i] and l - baseline[i] >= MIN_EXTRA_MS:
                        slowed += 1
                med_change = (statistics.median(cur) / statistics.median(old)
                              if cur and old else 1.0)
                A["retention"] = dict(age_h=age_h, med_change=med_change, slowed=slowed,
                                      slowed_pct=slowed / max(1, len(cur)) * 100.0)

            self._finish_analysis(st, drv, res, checked, add_retention)
            if res["bad_sectors"] or res["read_errors"]:
                self.log(f">>> {res['bad_sectors']} sector(s) lost or changed after {age_h:.1f} h: "
                         "this drive does not hold data reliably.")
        finally:
            buf.free()
        res["retention_age_h"] = age_h
        return res

    # ---- read-only scan of the whole physical drive -----------------------------
    def read_scan(self, drv):
        res = dict(drive=drv["letter"], verified=0, bad_sectors=0, read_errors=0,
                   read_speed=0.0, aborted=False, write_error=None)
        disk, size = drv.get("disk"), drv.get("disk_size")
        if disk is None or not size:
            self.log("Disk number/size unknown, so the drive can't be opened raw.")
            res.update(analysis=None, level=None, reasons=[])
            return res
        path = rf"\\.\PhysicalDrive{int(disk)}"
        nblocks = math.ceil(size / BLOCK)
        st = RunStats("scan", nblocks, has_write=False)
        st.preallocate(nblocks)
        self.q.put(("stats", st))
        self.setup_bars(["Read", "Re-read"], [0.85, 0.15])
        self.log(f"Read-only scan of {path} ({fmt_size(size)}). Nothing is written.")
        buf = AlignedBuffer(BLOCK)
        try:
            try:
                fh = RawFile(path, write=False, device=True)
            except OSError as e:
                self.log(f"Cannot open {path}: {e}. Run as Administrator.")
                res.update(analysis=None, level=None, reasons=[])
                return res
            with fh:
                io_time = 0.0
                done = 0
                consec = 0
                last_ui = 0.0
                for bi in range(nblocks):
                    if self.stop.is_set():
                        res["aborted"] = True
                        break
                    off = bi * BLOCK
                    want = min(BLOCK, size - off)
                    want -= want % 4096
                    if want <= 0:
                        break
                    try:
                        fh.seek(off)
                        t0 = time.perf_counter()
                        n = fh.read(buf, want)
                        dt = time.perf_counter() - t0
                        if n < want:
                            raise OSError(0, f"short read ({n} of {want} bytes)")
                        io_time += dt
                        st.set_read(bi, dt * 1000.0 if want == BLOCK else 0.0, ST_OK,
                                    zlib.crc32(buf.get(n)))
                        consec = 0
                    except OSError as e:
                        st.set_read(bi, 0.0, ST_READERR)
                        res["read_errors"] += 1
                        consec += 1
                        self.log(f"READ ERROR at {fmt_size(off)}: {e}")
                        if consec >= 32:
                            self.log("32 read errors in a row: the device stopped responding. "
                                     "Scan aborted.")
                            res["aborted"] = True
                            break
                    done += want
                    now = time.perf_counter()
                    if now - last_ui > 0.25 or bi == nblocks - 1:
                        last_ui = now
                        spd = done / io_time / 1e6 if io_time else 0
                        eta = (size - done) / (spd * 1e6) if spd else 0
                        self.bar(0, done / size,
                                 f"{done / size * 100:5.1f}%   {fmt_size(done)} / {fmt_size(size)}"
                                 f"   {spd:.1f} MB/s   ETA {fmt_eta(eta)}   errors: "
                                 f"{res['read_errors']}")
                res["read_speed"] = done / io_time / 1e6 if io_time else 0.0
                self.log(f"Scan done: {fmt_size(done)} at {res['read_speed']:.1f} MB/s, "
                         f"{res['read_errors']} read error(s).")
                if not self.stop.is_set():
                    self._reread(st, DeviceBlocks(fh, size), buf, 1)
                if self.stop.is_set():
                    res["aborted"] = True
            self._finish_analysis(st, drv, res, done)
        finally:
            buf.free()
        return res

    # ---- health info --------------------------------------------------------
    def health_info(self, drv):
        self.log(f"=== Health info for {drv['letter']}: ===")
        for k, lbl in (("label", "Volume label"), ("fs", "File system"),
                       ("total", "Volume size"), ("free", "Free space"),
                       ("dtype", "Drive type"), ("bus", "Bus"), ("model", "Model"),
                       ("serial", "Serial"), ("disk", "Disk #"), ("health", "Windows health"),
                       ("op", "Operational status"), ("readonly", "Read-only")):
            v = drv.get(k)
            if k in ("total", "free") and isinstance(v, int):
                v = fmt_size(v)
            if v not in (None, ""):
                self.log(f"  {lbl:<22}{v}")

        verdict = []
        if drv.get("health") and drv["health"] not in ("Healthy", ""):
            verdict.append(f"Windows reports disk health = {drv['health']}")

        disk = drv.get("disk")
        if disk is None:
            self.log("  (No disk number. Partition info unavailable, so detailed counters were skipped.)")
        else:
            self.progress(0.3, "Querying storage reliability counters ...")
            h = ps_json(PS_HEALTH.replace("__DISK__", str(int(disk))), timeout=90) or {}
            self.log("  --- Physical disk ---")
            for k in ("MediaType", "HealthStatus", "OperationalStatus", "Firmware"):
                if h.get(k):
                    self.log(f"  {k:<22}{h[k]}")
            if h.get("CountersAvailable"):
                self.log("  --- Reliability counters ---")
                for k in ("Temperature", "TemperatureMax", "Wear", "PowerOnHours",
                          "ReadErrorsTotal", "ReadErrorsUncorrected", "WriteErrorsTotal",
                          "WriteErrorsUncorrected", "StartStopCycleCount"):
                    if h.get(k) is not None:
                        self.log(f"  {k:<22}{h[k]}")
                for k in ("ReadErrorsUncorrected", "WriteErrorsUncorrected"):
                    if (h.get(k) or 0) > 0:
                        verdict.append(f"{k} = {h[k]}")
                if (h.get("Wear") or 0) >= 90:
                    verdict.append(f"Wear = {h['Wear']}%")
            else:
                note = "" if is_admin() else " (run as Administrator to try)"
                self.log(f"  Reliability counters: not available{note}. "
                         "Most USB flash drives don't report them.")

            ev = h.get("DiskEvents30d") or {}
            self.log("  --- Windows 'disk' events, last 30 days ---")
            if ev:
                for eid, cnt in sorted(ev.items(), key=lambda x: int(x[0])):
                    self.log(f"  Event {eid:<5} {EVENT_NAMES.get(eid, ''):<28} x{cnt}")
                self.log(f"  Most recent: {h.get('LastDiskEvent')}")
                for bad_id in ("7", "11", "51", "52"):
                    if bad_id in ev:
                        verdict.append(f"{ev[bad_id]}x event {bad_id} "
                                       f"({EVENT_NAMES[bad_id]})")
            else:
                self.log("  None. No bad-block or I/O errors logged for this disk.")

            sc = find_smartctl()
            if sc:
                self.progress(0.7, "Running smartctl ...")
                self.log("  --- smartctl ---")
                out = self._smartctl(sc, disk)
                for line in out.splitlines():
                    self.log("  " + line)
                if "FAILED" in out and "overall-health" in out:
                    verdict.append("SMART overall-health FAILED")
            else:
                self.log("  smartctl not found. Install smartmontools for SMART data "
                         "(works with some USB SSD/HDD bridges, rarely with flash sticks).")

        if verdict:
            self.log("  >>> WARNINGS: " + "; ".join(verdict))
        else:
            self.log("  >>> No health warnings found. For flash drives, run the surface test "
                     "to confirm.")
        return {"warnings": verdict}

    def _smartctl(self, exe, disk):
        dev = f"/dev/pd{int(disk)}"
        out = ""
        for args in (["-H", "-i", "-A", dev], ["-d", "sat", "-H", "-i", "-A", dev]):
            try:
                r = subprocess.run([exe] + args, capture_output=True, timeout=60,
                                   creationflags=CREATE_NO_WINDOW)
                out = r.stdout.decode("utf-8", "replace")
            except Exception as e:
                out = f"smartctl error: {e}"
            if "Unknown USB bridge" not in out and "specify device type" not in out:
                break
        # keep it readable
        keep = []
        for line in out.splitlines():
            if line.startswith(("smartctl ", "Copyright")) or not line.strip():
                continue
            keep.append(line)
        return "\n".join(keep[:60]) or "(no output)"

    # ---- chkdsk ---------------------------------------------------------------
    def chkdsk(self, letter):
        self.log(f"=== CHKDSK {letter}: (read-only, no repairs) ===")
        enc = "oem" if IS_WIN else "utf-8"
        try:
            self.proc = subprocess.Popen(["chkdsk", f"{letter}:"], stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT,
                                         creationflags=CREATE_NO_WINDOW)
        except Exception as e:
            self.log(f"Cannot start chkdsk: {e}")
            return {"rc": None}
        text_all = []
        for raw in iter(self.proc.stdout.readline, b""):
            if self.stop.is_set():
                self.proc.terminate()
                self.log("Stopped by user.")
                break
            line = raw.decode(enc, "replace")
            parts = [p.strip() for p in line.split("\r") if p.strip()]
            if not parts:
                continue
            last = parts[-1]
            if "percent" in last.lower() or "%" in last:
                self.progress(None, last)
            else:
                self.log("  " + last)
                text_all.append(last)
        rc = self.proc.wait()
        self.proc = None
        blob = "\n".join(text_all).lower()
        if "access denied" in blob or "administrator" in blob or "privileges" in blob:
            self.log("  >>> CHKDSK needs Administrator rights. Use 'Restart as Admin'.")
        elif rc == 0:
            self.log("  >>> CHKDSK: no problems found.")
        else:
            self.log(f"  >>> CHKDSK found problems (exit code {rc}). Back up the data, then run "
                     f"'chkdsk {letter}: /f' from an admin prompt to repair.")
        return {"rc": rc}


# --------------------------------------------------------------------------- #
#  Formatting
# --------------------------------------------------------------------------- #
def fmt_size(n):
    if n is None:
        return ""
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024


def fmt_eta(s):
    s = int(max(0, s))
    h, r = divmod(s, 3600)
    m, s = divmod(r, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def fmt_gb(n):
    """Compact position label (map, chart, areas)."""
    n = n or 0
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.2f} GB"
    return f"{n / 1024 ** 2:.0f} MB"


# --------------------------------------------------------------------------- #
#  GUI widgets: block map, speed chart, history
# --------------------------------------------------------------------------- #
class BlockMap(ttk.Frame):
    """Victoria/HD Tune-style grid. Each cell covers one or more 4 MB blocks and
    shows the worst class inside it. Hover for details."""

    COLS = 64
    MAX_ROWS = 40

    def __init__(self, master):
        super().__init__(master, padding=6)
        self.canvas = tk.Canvas(self, background="white", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        leg = ttk.Frame(self)
        leg.pack(fill="x", pady=(6, 0))
        for c in (CLS_OK, CLS_SLOW, CLS_WEAK, CLS_CRIT, CLS_BAD, CLS_FAKE,
                  CLS_WRITTEN, CLS_UNTESTED):
            sw = tk.Canvas(leg, width=12, height=12, highlightthickness=1,
                           highlightbackground="#888", background=CLS_COLORS[c])
            sw.pack(side="left", padx=(8, 3))
            lbl = ttk.Label(leg, text=CLS_NAMES[c])
            lbl.pack(side="left")
            for w in (sw, lbl):
                w.bind("<Enter>", lambda e, c=c: self.info.config(
                    text=f"{CLS_NAMES[c]}: {CLS_HELP[c]}"))
        self.info = ttk.Label(self, text="Run a surface test or read scan to fill the map.",
                              font=("Consolas", 9))
        self.info.pack(fill="x", pady=(4, 0))
        self.st = None
        self.rects = []
        self.cell_cls = []
        self.cls = None
        self.per = 1
        self.ncells = 0
        self.layout_n = 0
        self.ver = -1
        self.cw = self.ch = 1
        self._job = None
        self.canvas.bind("<Configure>", self._on_resize)
        self.canvas.bind("<Motion>", self._on_motion)

    def _on_resize(self, _e):
        if self._job:
            self.after_cancel(self._job)
        self._job = self.after(150, self.rebuild)

    def set_stats(self, st):
        self.st = st
        self.rebuild()

    def rebuild(self):
        self._job = None
        c = self.canvas
        c.delete("all")
        self.rects = []
        if not self.st:
            return
        n = max(self.st.est, self.st.total, 1)
        ncells = min(n, self.COLS * self.MAX_ROWS)
        self.per = math.ceil(n / ncells)
        self.ncells = math.ceil(n / self.per)
        self.layout_n = n
        rows = math.ceil(self.ncells / self.COLS)
        W = max(c.winfo_width(), 200)
        H = max(c.winfo_height(), 100)
        self.cw = (W - 4) / self.COLS
        self.ch = max(2.0, min(self.cw, (H - 4) / max(rows, 1)))
        for k in range(self.ncells):
            r, col = divmod(k, self.COLS)
            x0, y0 = 2 + col * self.cw, 2 + r * self.ch
            self.rects.append(c.create_rectangle(x0, y0, x0 + self.cw - 1, y0 + self.ch - 1,
                                                 fill=CLS_COLORS[CLS_UNTESTED], outline=""))
        self.cell_cls = [-1] * self.ncells
        self.info.config(text=f"{self.ncells} cells, each = {self.per} block(s) of 4 MB "
                              f"({fmt_size(self.per * BLOCK)}). Hover for details.")
        self.ver = -1
        self.refresh()

    def refresh(self):
        st = self.st
        if not st or st.version == self.ver:
            return
        if max(st.est, st.total) > self.layout_n:
            self.rebuild()
            return
        self.ver = st.version
        cls = st.final_cls if st.final_cls is not None else live_classes(st)
        self.cls = cls
        n = len(cls)
        per = self.per
        for k in range(self.ncells):
            a = k * per
            v = max(cls[a:min(a + per, n)]) if a < n else CLS_UNTESTED
            if v != self.cell_cls[k]:
                self.cell_cls[k] = v
                self.canvas.itemconfig(self.rects[k], fill=CLS_COLORS[v])

    def _on_motion(self, e):
        st, cls = self.st, self.cls
        if not st or not self.rects or cls is None:
            return
        col = int((e.x - 2) // self.cw)
        row = int((e.y - 2) // self.ch)
        if not 0 <= col < self.COLS or row < 0:
            return
        k = row * self.COLS + col
        if k >= self.ncells:
            return
        a = k * self.per
        b = min(a + self.per, len(cls))
        if a >= b:
            self.info.config(text=f"{fmt_gb(a * BLOCK)}: not tested")
            return
        worst = max(range(a, b), key=lambda i: (cls[i], st.read_ms[i]))
        c = cls[worst]
        txt = (f"{fmt_gb(a * BLOCK)}-{fmt_gb(b * BLOCK)} ({b - a} block(s)) | "
               f"worst: {CLS_NAMES[c]}")
        ms = st.read_ms[worst]
        if ms > 0:
            txt += f" | read {ms:.0f} ms = {mbs(ms):.1f} MB/s"
            if st.gmed:
                txt += f" ({ms / st.gmed:.1f}x median)"
        rr = st.rereads.get(worst)
        if rr:
            txt += " | re-reads: " + ", ".join(f"{x:.0f}" for x in rr) + " ms"
        if worst in st.unstable:
            txt += " | UNSTABLE"
        self.info.config(text=txt)


class SpeedChart(ttk.Frame):
    """Write / read speed vs position, plus the slowest read in each pixel column."""

    def __init__(self, master):
        super().__init__(master, padding=6)
        self.canvas = tk.Canvas(self, background="white", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.st = None
        self.ver = -1
        self.canvas.bind("<Configure>", lambda e: self.refresh(force=True))

    def set_stats(self, st):
        self.st = st
        self.refresh(force=True)

    def refresh(self, force=False):
        st = self.st
        c = self.canvas
        if not st:
            return
        if st.version == self.ver and not force:
            return
        self.ver = st.version
        c.delete("all")
        W, H = max(c.winfo_width(), 300), max(c.winfo_height(), 150)
        L, R, T, B = 56, 34, 26, 32
        n = st.total
        if n < 2:
            c.create_text(W / 2, H / 2, text="No data yet", fill="#888")
            return
        pw, ph = W - L - R, H - T - B
        buckets = max(1, min(int(pw), n))
        per = n / buckets
        wr, rd, rmin = [], [], []
        for k in range(buckets):
            a = int(k * per)
            b = max(a + 1, int((k + 1) * per))
            ws = [mbs(x) for x in st.write_ms[a:b] if x > 0] if st.has_write else []
            rs = [mbs(eff_ms(st, i)) for i in range(a, min(b, n))
                  if st.read_ms[i] > 0 and st.status[i] == ST_OK]
            wr.append(sum(ws) / len(ws) if ws else None)
            rd.append(sum(rs) / len(rs) if rs else None)
            rmin.append(min(rs) if rs else None)
        vals = [v for v in wr + rd if v]
        ymax = (max(vals) if vals else 1.0) * 1.15
        for j in range(6):
            y = T + ph - ph * j / 5
            c.create_line(L, y, L + pw, y, fill="#eeeeee")
            c.create_text(L - 6, y, text=f"{ymax * j / 5:.0f}", anchor="e", fill="#666",
                          font=("Segoe UI", 8))
        c.create_text(12, T + ph / 2, text="MB/s", angle=90, fill="#666", font=("Segoe UI", 8))
        for j in range(5):
            x = L + pw * j / 4
            c.create_line(x, T + ph, x, T + ph + 4, fill="#999")
            c.create_text(x, T + ph + 14, text=fmt_gb(n * BLOCK * j / 4), fill="#666",
                          font=("Segoe UI", 8))
        c.create_rectangle(L, T, L + pw, T + ph, outline="#bbbbbb")

        def draw(series, color, width):
            seg = []
            for k, v in enumerate(series):
                if v is None:
                    if len(seg) >= 4:
                        c.create_line(*seg, fill=color, width=width)
                    seg = []
                    continue
                x = L + pw * (k + 0.5) / buckets
                y = T + ph - ph * min(v, ymax) / ymax
                seg += [x, y]
            if len(seg) >= 4:
                c.create_line(*seg, fill=color, width=width)
            elif len(seg) == 2:
                c.create_oval(seg[0] - 2, seg[1] - 2, seg[0] + 2, seg[1] + 2,
                              fill=color, outline="")

        draw(rmin, "#ef9a9a", 1)
        if st.has_write:
            draw(wr, "#1e88e5", 2)
        draw(rd, "#2e7d32", 2)
        x = L + 8
        items = ([("Write", "#1e88e5")] if st.has_write else []) + \
            [("Read (avg)", "#2e7d32"), ("Read (slowest block)", "#ef9a9a")]
        for name, color in items:
            c.create_line(x, 13, x + 18, 13, fill=color, width=3)
            c.create_text(x + 22, 13, text=name, anchor="w", font=("Segoe UI", 8))
            x += 30 + 7 * len(name)


class HistoryView(ttk.Frame):
    COLS = (("date", "Date", 120), ("kind", "Test", 70), ("tested", "Tested", 75),
            ("write", "Write MB/s", 75), ("read", "Read MB/s", 75), ("p99", "p99 x", 50),
            ("slow", "Slow %", 55), ("weak", "Weak %", 60), ("crit", "Crit %", 55),
            ("bad", "Bad", 45), ("level", "Level", 90))

    def __init__(self, master):
        super().__init__(master, padding=6)
        self.title = ttk.Label(self, text="Select a drive to see its history.",
                               font=("Segoe UI", 9, "bold"))
        self.title.pack(fill="x")
        self.tree = ttk.Treeview(self, columns=[c[0] for c in self.COLS], show="headings",
                                 height=8)
        for key, txt, w in self.COLS:
            self.tree.heading(key, text=txt)
            self.tree.column(key, width=w, anchor="w", stretch=(key == "date"))
        self.tree.pack(fill="both", expand=True, pady=4)
        self.tree.tag_configure("bad", foreground="#b00020")
        self.tree.tag_configure("warn", foreground="#a15c00")
        self.trend = ttk.Label(self, text="", justify="left", font=("Consolas", 9))
        self.trend.pack(fill="x")
        ttk.Label(self, text=f"Stored in {HIST_DIR}", foreground="#777").pack(fill="x")

    def show(self, drv):
        self.tree.delete(*self.tree.get_children())
        if not drv:
            return
        key = drive_key(drv)
        hist = load_history(key)
        self.title.config(text=f"{drv.get('model') or 'Drive'}  [{key}]: {len(hist)} run(s)")
        for e in reversed(hist):
            lvl = e.get("level", "")
            tag = ("bad",) if lvl in ("BAD", "FAKE", "WORN") else \
                  ("warn",) if lvl == "DEGRADING" else ()
            self.tree.insert("", "end", tags=tag, values=(
                e.get("date", "").replace("T", " ")[:16], e.get("kind", ""),
                fmt_size(e.get("tested")), e.get("write_mbs") or "", e.get("read_mbs", ""),
                e.get("p99x", ""), e.get("pct_slow", ""), e.get("pct_weak", ""),
                e.get("pct_crit", ""), e.get("bad", ""), lvl))
        lines = []
        for kind in ("surface", "scan", "retention"):
            runs = [e for e in hist if e.get("kind") == kind]
            if len(runs) >= 2:
                a, b = runs[0], runs[-1]
                ra, rb = a.get("read_mbs") or 0, b.get("read_mbs") or 0
                chg = f"{(rb / ra - 1) * 100:+.0f}%" if ra else "n/a"
                lines.append(f"{kind:<9} {len(runs)} runs since {a['date'][:10]}: read "
                             f"{ra:.1f} -> {rb:.1f} MB/s ({chg}), weak "
                             f"{a.get('pct_weak', 0):.2f}% -> {b.get('pct_weak', 0):.2f}%")
        self.trend.config(text="\n".join(lines) or
                          "Trend appears after two or more runs of the same test.")


# --------------------------------------------------------------------------- #
#  Main window
# --------------------------------------------------------------------------- #
class App(tk.Tk):
    COLS = (("drive", "Drive", 55), ("label", "Label", 110), ("fs", "FS", 60),
            ("total", "Size", 85), ("free", "Free", 85), ("bus", "Bus", 60),
            ("model", "Model", 220), ("health", "Health", 80))

    def __init__(self):
        super().__init__()
        self.title(f"{APP_TITLE} {__version__}" + ("  [Administrator]" if is_admin() else ""))
        self.geometry("1060x900")
        self.minsize(880, 680)
        self.q = queue.Queue()
        self.worker = None
        self.thread = None
        self.drives = {}
        self.show_all = tk.BooleanVar(value=False)
        self.mode = tk.StringVar(value="quick")
        self.quick_mb = tk.IntVar(value=1024)
        self.keep = tk.BooleanVar(value=False)
        self._last_draw = 0.0
        self._build()
        self.after(100, self._poll)
        self.refresh()

    # ---- layout ----
    def _build(self):
        top = ttk.Frame(self, padding=(8, 8, 8, 0))
        top.pack(fill="x")
        ttk.Button(top, text="⟳ Refresh", command=self.refresh).pack(side="left")
        ttk.Checkbutton(top, text="Show all drives (incl. internal)", variable=self.show_all,
                        command=self.refresh).pack(side="left", padx=10)
        if not is_admin():
            ttk.Button(top, text="Restart as Admin", command=self._elevate).pack(side="right")
            ttk.Label(top, text="Not admin: read scan/counters/CHKDSK limited",
                      foreground="#a15c00").pack(side="right", padx=8)

        tf = ttk.Frame(self, padding=8)
        tf.pack(fill="x")
        self.tree = ttk.Treeview(tf, columns=[c[0] for c in self.COLS], show="headings",
                                 height=5, selectmode="browse")
        for key, txt, w in self.COLS:
            self.tree.heading(key, text=txt)
            self.tree.column(key, width=w, anchor="w", stretch=(key == "model"))
        self.tree.pack(fill="x")
        self.tree.tag_configure("warn", foreground="#b00020")
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._show_history())

        tests = ttk.LabelFrame(self, text="Tests", padding=8)
        tests.pack(fill="x", padx=8)
        self.buttons = []
        for col, (txt, cmd) in enumerate((("Health Info", self.do_health),
                                          ("Surface / Fake-Capacity Test", self.do_surface),
                                          ("Read Scan (read-only)", self.do_scan),
                                          ("Verify Retention", self.do_retention),
                                          ("CHKDSK (read-only)", self.do_chkdsk))):
            b = ttk.Button(tests, text=txt, command=cmd)
            b.grid(row=0, column=col, padx=3, pady=2, sticky="ew")
            self.buttons.append(b)
        self.btn_stop = ttk.Button(tests, text="■ Stop", command=self.do_stop, state="disabled")
        self.btn_stop.grid(row=0, column=5, padx=3, pady=2, sticky="ew")

        opt = ttk.Frame(tests)
        opt.grid(row=1, column=0, columnspan=6, sticky="w", pady=(6, 0))
        ttk.Label(opt, text="Surface test:").pack(side="left")
        ttk.Radiobutton(opt, text="Quick", value="quick", variable=self.mode).pack(side="left", padx=(8, 2))
        ttk.Spinbox(opt, from_=64, to=1048576, increment=256, width=8,
                    textvariable=self.quick_mb).pack(side="left")
        ttk.Label(opt, text="MB").pack(side="left", padx=(2, 12))
        ttk.Radiobutton(opt, text="Full: write until disk full (detects fake capacity)",
                        value="full", variable=self.mode).pack(side="left")
        ttk.Checkbutton(opt, text="Keep data for retention test", variable=self.keep).pack(
            side="left", padx=(16, 0))
        for i in range(6):
            tests.columnconfigure(i, weight=1)

        pf = ttk.Frame(self, padding=(8, 6))
        pf.pack(fill="x")
        self.pbar = ttk.Progressbar(pf, maximum=1.0)
        self.pbar.pack(fill="x")
        self.status = ttk.Label(pf, text="Ready")
        self.status.pack(fill="x", pady=(4, 0))
        ph = ttk.Frame(pf)
        ph.pack(fill="x", pady=(6, 0))
        self.phase_rows = []
        for row in range(3):
            t = ttk.Label(ph, text="", width=8)
            b = ttk.Progressbar(ph, maximum=1.0)
            lbl = ttk.Label(ph, text="", width=62, font=("Consolas", 9))
            t.grid(row=row, column=0, sticky="w")
            b.grid(row=row, column=1, sticky="ew", pady=1)
            lbl.grid(row=row, column=2, sticky="w", padx=(8, 0))
            self.phase_rows.append((t, b, lbl))
            for w in (t, b, lbl):
                w.grid_remove()
        ph.columnconfigure(1, weight=1)

        self.verdict = tk.Label(self, text="", font=("Segoe UI", 10, "bold"), anchor="w",
                                justify="left", padx=10, pady=6, wraplength=1000)
        self.verdict.pack(fill="x", padx=8)

        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=8, pady=(4, 8))
        lf = ttk.Frame(self.nb, padding=4)
        self.logbox = ScrolledText(lf, height=10, font=("Consolas", 9), wrap="word")
        self.logbox.pack(fill="both", expand=True)
        bar = ttk.Frame(lf)
        bar.pack(fill="x", pady=(4, 0))
        ttk.Button(bar, text="Clear log", command=lambda: self.logbox.delete("1.0", "end")).pack(side="left")
        ttk.Button(bar, text="Copy log", command=self._copy_log).pack(side="left", padx=6)
        self.blockmap = BlockMap(self.nb)
        self.chart = SpeedChart(self.nb)
        self.history = HistoryView(self.nb)
        self.nb.add(lf, text="Log")
        self.nb.add(self.blockmap, text="Block map")
        self.nb.add(self.chart, text="Speed")
        self.nb.add(self.history, text="History")
        self.nb.bind("<<NotebookTabChanged>>", lambda e: self.chart.refresh(force=True))

    # ---- helpers ----
    def log(self, msg):
        self.logbox.insert("end", time.strftime("%H:%M:%S  ") + msg + "\n")
        self.logbox.see("end")

    def _copy_log(self):
        self.clipboard_clear()
        self.clipboard_append(self.logbox.get("1.0", "end"))

    def _elevate(self):
        if self._busy():
            return
        if relaunch_as_admin():
            self.destroy()

    def _busy(self):
        if self.thread and self.thread.is_alive():
            messagebox.showinfo(APP_TITLE, "A task is already running.")
            return True
        return False

    def _selected(self, quiet=False):
        sel = self.tree.selection()
        if not sel:
            if not quiet:
                messagebox.showwarning(APP_TITLE, "Select a drive first.")
            return None
        return self.drives.get(sel[0])

    def _show_history(self):
        self.history.show(self._selected(quiet=True))

    def _set_running(self, running):
        for b in self.buttons:
            b.config(state="disabled" if running else "normal")
        self.btn_stop.config(state="normal" if running else "disabled")

    def _set_bars(self, titles):
        for k, (t, b, lbl) in enumerate(self.phase_rows):
            if k < len(titles) and titles[k]:
                t.config(text=titles[k])
                b.config(value=0)
                lbl.config(text="")
                for w in (t, b, lbl):
                    w.grid()
            else:
                for w in (t, b, lbl):
                    w.grid_remove()

    def _start(self, fn, *args, kind=""):
        self.worker = Worker(self.q)
        self._set_running(True)
        self.pbar.config(value=0)
        self._set_bars([])
        self.verdict.config(text="", bg=self.cget("bg"))

        def run():
            try:
                res = getattr(self.worker, fn)(*args)
            except Exception as e:
                self.q.put(("log", f"ERROR: {e}"))
                res = None
            self.q.put(("done", kind, res))

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def _poll(self):
        try:
            while True:
                msg = self.q.get_nowait()
                if msg[0] == "log":
                    self.log(msg[1])
                elif msg[0] == "progress":
                    if msg[1] is not None:
                        self.pbar.config(value=msg[1])
                    self.status.config(text=msg[2])
                elif msg[0] == "bars":
                    self._set_bars(msg[1])
                elif msg[0] == "bar":
                    _, idx, frac, text = msg
                    if idx < len(self.phase_rows):
                        _, b, lbl = self.phase_rows[idx]
                        b.config(value=frac)
                        lbl.config(text=text)
                elif msg[0] == "stats":
                    self.blockmap.set_stats(msg[1])
                    self.chart.set_stats(msg[1])
                elif msg[0] == "drives":
                    self._fill_tree(msg[1])
                elif msg[0] == "done":
                    self._finish(msg[1], msg[2])
        except queue.Empty:
            pass
        now = time.perf_counter()
        if now - self._last_draw > 0.5:
            self._last_draw = now
            self.blockmap.refresh()
            if self.nb.select() == str(self.chart):
                self.chart.refresh()
        self.after(100, self._poll)

    def _show_verdict(self, text, level):
        colors = {"ok": "#d7f5dd", "warn": "#fff1c2", "bad": "#ffd6d6"}
        self.verdict.config(text=text, bg=colors.get(level, self.cget("bg")))

    # ---- drive list ----
    def refresh(self):
        if not IS_WIN:
            self.log("This tool requires Windows.")
            return
        self.status.config(text="Scanning drives ...")
        show_all = self.show_all.get()

        def scan():
            mask = k32.GetLogicalDrives()
            info = {}
            for i in range(26):
                if mask & (1 << i):
                    L = chr(65 + i)
                    dt = k32.GetDriveTypeW(f"{L}:\\")
                    if dt in (4, 5):          # skip network & optical
                        continue
                    info[L] = {"letter": L, "dtype": DRIVE_TYPES.get(dt, "?"), "dt": dt}
            try:
                pmap = ps_json(PS_DISK_MAP, timeout=60) or []
                if isinstance(pmap, dict):
                    pmap = [pmap]
            except Exception as e:
                pmap = []
                self.q.put(("log", f"PowerShell query failed: {e}"))
            for p in pmap:
                L = p.get("Letter")
                if L in info:
                    info[L].update(bus=p.get("Bus"), model=p.get("Model"), serial=p.get("Serial"),
                                   health=p.get("Health"), op=p.get("Op"), disk=p.get("Disk"),
                                   disk_size=p.get("DiskSize"), readonly=p.get("ReadOnly"))
            sysdrive = os.environ.get("SystemDrive", "C:")[0].upper()
            out = []
            for L, d in sorted(info.items()):
                if not show_all and not (d["dt"] == 2 or d.get("bus") == "USB"):
                    continue
                v = volume_info(f"{L}:\\")
                if v:
                    d.update(label=v[0], fs=v[1], total=v[2], free=v[3])
                else:
                    d.update(label="(no media)", fs="", total=None, free=None)
                d["system"] = (L == sysdrive)
                out.append(d)
            self.q.put(("drives", out))
            self.q.put(("progress", None, f"Found {len(out)} drive(s)"))

        threading.Thread(target=scan, daemon=True).start()

    def _fill_tree(self, drives):
        prev = self.tree.selection()
        self.tree.delete(*self.tree.get_children())
        self.drives = {}
        for d in drives:
            iid = d["letter"]
            self.drives[iid] = d
            health = d.get("health") or ""
            tags = ("warn",) if health and health != "Healthy" else ()
            self.tree.insert("", "end", iid=iid, tags=tags, values=(
                f"{iid}:", d.get("label", ""), d.get("fs", ""), fmt_size(d.get("total")),
                fmt_size(d.get("free")), d.get("bus") or d["dtype"], d.get("model", ""), health))
        if prev and prev[0] in self.drives:
            self.tree.selection_set(prev[0])
        elif len(drives) == 1:
            self.tree.selection_set(drives[0]["letter"])
        if not drives:
            self.log("No USB/removable drives found. Plug one in and press Refresh, "
                     "or tick 'Show all drives'.")
        self._show_history()

    # ---- actions ----
    def do_health(self):
        if self._busy():
            return
        d = self._selected()
        if d:
            self._start("health_info", d, kind="health")

    def do_chkdsk(self):
        if self._busy():
            return
        d = self._selected()
        if not d:
            return
        if not d.get("fs"):
            messagebox.showwarning(APP_TITLE, "No readable file system on this drive.")
            return
        self._start("chkdsk", d["letter"], kind="chkdsk")

    def _retention_present(self, letter):
        return os.path.exists(os.path.join(f"{letter}:\\", TEST_DIR, RETENTION_FILE))

    def do_surface(self):
        if self._busy():
            return
        d = self._selected()
        if not d:
            return
        if d.get("system"):
            messagebox.showerror(APP_TITLE, "Refusing to run the write test on the system drive.")
            return
        if not d.get("fs"):
            messagebox.showwarning(APP_TITLE, "Drive has no mounted file system. Format it first.")
            return
        if d.get("readonly"):
            messagebox.showwarning(APP_TITLE, "Drive is write-protected.")
            return
        if self._retention_present(d["letter"]):
            if not messagebox.askyesno(APP_TITLE, "This drive holds retention test data from an "
                                       "earlier run. A new surface test deletes it.\n\n"
                                       "Continue?"):
                return
            self._delete_retention(d["letter"], quiet=True)
        free = free_bytes(f"{d['letter']}:\\")
        fill = self.mode.get() == "full"
        keep = self.keep.get()
        if fill:
            size = free                  # estimate only; writes continue until disk full
            if size < SECTOR:
                messagebox.showwarning(APP_TITLE, "The drive is already full.")
                return
            what = f"test data until the disk is full (about {fmt_size(size)})"
        else:
            try:
                size = min(max(0, free - MARGIN), int(self.quick_mb.get()) * 1024 * 1024)
            except (tk.TclError, ValueError):
                messagebox.showwarning(APP_TITLE, "Invalid size.")
                return
            size -= size % BLOCK
            if size < BLOCK:
                messagebox.showwarning(APP_TITLE, "Not enough free space on the drive.")
                return
            what = f"{fmt_size(size)} of test data"
        msg = (f"Write and verify {what} on {d['letter']}: "
               f"({d.get('label') or 'no label'}, {d.get('model') or ''})?\n\n"
               "Existing files are NOT touched; only free space is used. "
               + ("The test data will be KEPT on the drive for the retention check."
                  if keep else "The test files are deleted afterwards.")
               + "\n\nNote: a fake/counterfeit drive can corrupt existing files when it "
               "is filled. Back up anything important first.")
        if not messagebox.askyesno(APP_TITLE, msg):
            return
        self.log(f"=== Surface test {d['letter']}: "
                 f"{'fill until disk full' if fill else fmt_size(size)}"
                 f"{' + keep for retention' if keep else ''} ===")
        self._start("surface_test", d, size, fill, keep, kind="surface")

    def do_scan(self):
        if self._busy():
            return
        d = self._selected()
        if not d:
            return
        if not is_admin():
            if messagebox.askyesno(APP_TITLE, "The read-only scan opens the physical drive "
                                   "directly, which needs Administrator rights.\n\n"
                                   "Restart as Administrator now?"):
                self._elevate()
            return
        if d.get("disk") is None or not d.get("disk_size"):
            messagebox.showwarning(APP_TITLE, "Disk number/size unknown for this drive.")
            return
        self.log(f"=== Read-only scan {d['letter']}: (disk {d['disk']}, "
                 f"{fmt_size(d['disk_size'])}) ===")
        self._start("read_scan", d, kind="scan")

    def do_retention(self):
        if self._busy():
            return
        d = self._selected()
        if not d:
            return
        if not self._retention_present(d["letter"]):
            messagebox.showinfo(APP_TITLE, "No retention data on this drive.\n\nRun a surface "
                                "test with 'Keep data for retention test' ticked, unplug the "
                                "drive and store it for a while, then come back here.")
            return
        self.log(f"=== Retention verify {d['letter']}: ===")
        self._start("retention_verify", d, kind="retention")

    def _delete_retention(self, letter, quiet=False):
        folder = os.path.join(f"{letter}:\\", TEST_DIR)
        n = 0
        try:
            for f in os.listdir(folder):
                if f.endswith(TEST_EXT) or f == RETENTION_FILE:
                    os.remove(os.path.join(folder, f))
                    n += 1
            os.rmdir(folder)
        except OSError:
            pass
        if not quiet:
            self.log(f"Retention test data removed ({n} file(s)).")

    def do_stop(self):
        if self.worker:
            self.worker.stop.set()
            if self.worker.proc:
                try:
                    self.worker.proc.terminate()
                except Exception:
                    pass
            self.status.config(text="Stopping ...")

    # ---- results ----
    def _finish(self, kind, res):
        self._set_running(False)
        self.pbar.config(value=1.0)
        self.blockmap.refresh()
        self.chart.refresh(force=True)
        if res is None:
            self.status.config(text="Finished with errors")
            return
        if kind in ("surface", "scan", "retention"):
            self._test_verdict(kind, res)
            self._show_history()
            if kind == "retention" and res.get("analysis") is not None:
                if messagebox.askyesno(APP_TITLE, "Retention check done.\n\nDelete the retention "
                                       "test data now?\n(No = keep it and check again later.)"):
                    self._delete_retention(res["drive"])
        elif kind == "health":
            w = res.get("warnings")
            if w:
                self._show_verdict("⚠ Health warnings: " + "; ".join(w), "bad")
            else:
                self._show_verdict("✔ No health warnings reported", "ok")
            self.status.config(text="Health query complete")
        elif kind == "chkdsk":
            rc = res.get("rc")
            if rc == 0:
                self._show_verdict("✔ CHKDSK: file system OK", "ok")
            elif rc is None:
                self._show_verdict("CHKDSK did not run", "warn")
            else:
                self._show_verdict(f"⚠ CHKDSK reported problems (exit {rc}). See log.", "warn")
            self.status.config(text="CHKDSK finished")
        self.refresh()

    def _test_verdict(self, kind, r):
        names = {"surface": "Surface test", "scan": "Read scan", "retention": "Retention check"}
        self.status.config(text=f"{names[kind]} finished")
        A, level = r.get("analysis"), r.get("level")
        if A is None or level is None:
            if r.get("reasons"):
                self._show_verdict("✖ " + "; ".join(r["reasons"]), "bad")
            return
        icon, style = LEVEL_STYLE[level]
        speeds = []
        if A.get("write_mbs"):
            speeds.append(f"write {A['write_mbs']:.1f}")
        if A.get("read_mbs"):
            speeds.append(f"read {A['read_mbs']:.1f}")
        sp = (" · " + " / ".join(speeds) + " MB/s (median)") if speeds else ""
        reasons = list(r.get("reasons") or [])
        if level == "FAKE":
            reasons.insert(0, f"only {fmt_size(r.get('verified', 0))} of "
                              f"{fmt_size(r.get('written', 0))} written read back correctly")
        if r.get("aborted"):
            reasons.append("stopped early: partial result")
        if level == "GOOD" and kind == "surface" and r.get("disk_full"):
            reasons.append("filled to disk full")
        text = f"{icon} {level}: " + "; ".join(reasons[:3]) + sp
        if A.get("notes"):
            text += "\nℹ " + A["notes"][0]
        self._show_verdict(text, "warn" if r.get("aborted") and level == "GOOD" else style)
        self.log(f"Result: {level}. Block map and Speed tabs show where.")


def main():
    if not IS_WIN:
        print("This tool is for Windows.")
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    App().mainloop()


if __name__ == "__main__":
    main()
