"""
USB Drive Health Checker (Windows) - usb_drive_health.py v1.2.0
==================================
Tkinter GUI, Python standard library only (3.8+).

Features
  * Lists USB / removable drives (bus type, model, serial, Windows health status)
  * Health info: Storage reliability counters, Windows disk error events (last 30 days),
    optional smartctl output if smartmontools is installed
  * Surface / fake-capacity test (H2testw-style): writes uniquely tagged data with
    unbuffered I/O (bypasses the Windows cache), reads it back and verifies every
    512-byte sector. It also reports real sequential write/read speeds.
  * CHKDSK read-only scan

Run as Administrator for reliability counters and CHKDSK.
"""

import ctypes
import json
import os
import queue
import shutil
import struct
import subprocess
import sys
import threading
import time
from array import array

import tkinter as tk
from tkinter import ttk, messagebox
from tkinter.scrolledtext import ScrolledText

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

    def __init__(self, path, write):
        access = GENERIC_WRITE if write else GENERIC_READ
        disp = CREATE_ALWAYS if write else OPEN_EXISTING
        flags = FILE_FLAG_NO_BUFFERING | (FILE_FLAG_WRITE_THROUGH if write
                                          else FILE_FLAG_SEQUENTIAL_SCAN)
        h = k32.CreateFileW(path, access, FILE_SHARE_READ, None, disp, flags, None)
        if h is None or h == INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        self.h = h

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
    """Every 512-byte sector starts with (absolute offset, run tag), followed
    by random data. A sector that comes back with a different offset means the
    drive mapped two addresses to the same flash: the sign of a fake-capacity drive."""

    STRIDE = SECTOR // 8   # uint64 slots per sector

    def __init__(self):
        self.base = os.urandom(BLOCK)
        self.tag = struct.unpack("<Q", os.urandom(8))[0] | 1
        n = BLOCK // SECTOR
        self.tags = array("Q", [self.tag]) * n

    def block(self, index):
        a = array("Q")
        a.frombytes(self.base)
        start = index * BLOCK
        a[0::self.STRIDE] = array("Q", range(start, start + BLOCK, SECTOR))
        a[1::self.STRIDE] = self.tags
        return a.tobytes()


# --------------------------------------------------------------------------- #
#  Workers (run in background threads, talk to GUI through a queue)
# --------------------------------------------------------------------------- #
class Worker:
    def __init__(self, q):
        self.q = q
        self.stop = threading.Event()
        self.proc = None

    def log(self, msg):
        self.q.put(("log", msg))

    def progress(self, frac, text):
        self.q.put(("progress", frac, text))

    def bar(self, which, frac, detail):
        """Per-phase bar for the surface test: which = 'write' | 'verify'."""
        self.q.put(("bar", which, frac, detail))

    # ---- surface / fake capacity -------------------------------------------
    TAIL_CHUNKS = (1024 * 1024, 256 * 1024, 64 * 1024, 16 * 1024, 4096, 512)

    @staticmethod
    def _is_full(e):
        code = getattr(e, "winerror", None) or getattr(e, "errno", None)
        return code in (ERROR_DISK_FULL, ERROR_HANDLE_DISK_FULL)

    def surface_test(self, letter, size_bytes, fill=False):
        """size_bytes: bytes to write. fill=True: keep writing until the disk is
        actually full (size_bytes is then only the estimate used for progress/ETA)."""
        root = f"{letter}:\\"
        folder = os.path.join(root, TEST_DIR)
        res = dict(drive=letter, requested=size_bytes, written=0, verified=0,
                   bad_sectors=0, aliased=0, first_bad=None, write_error=None,
                   read_errors=0, write_speed=0.0, read_speed=0.0, aborted=False,
                   disk_full=False)
        buf = None
        files = []                       # (path, first_block, nbytes)
        try:
            os.makedirs(folder, exist_ok=True)
            for f in os.listdir(folder):
                if f.endswith(TEST_EXT):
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
            written = 0                  # bytes
            last_ui = 0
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
                    self.progress(0.5 * frac,
                                  f"Writing  {fmt_size(written)} / "
                                  f"{'~' if fill else ''}{fmt_size(tot)}"
                                  f"   {spd:.1f} MB/s   ETA {fmt_eta(eta)}")
                    self.bar("write", frac,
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
                            io_time += time.perf_counter() - t0
                            fbytes += BLOCK
                            written += BLOCK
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
                            fbytes += part
                            written += part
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
            res["written"] = written
            res["write_speed"] = written / io_time / 1e6 if io_time else 0
            full_note = "  [disk full]" if res["disk_full"] else ""
            self.log(f"Write done: {fmt_size(written)} at {res['write_speed']:.1f} MB/s "
                     f"(elapsed {fmt_eta(time.perf_counter() - t_start)}){full_note}")
            if self.stop.is_set():
                res["aborted"] = True
                self.log("Stopped by user. Verifying what was written ...")
                self.stop.clear()

            # ---------------- READ / VERIFY ----------------
            io_time = 0.0
            checked = 0                  # bytes
            last_ui = 0
            for path, first, nbytes in files:
                if self.stop.is_set():
                    res["aborted"] = True
                    break
                try:
                    with RawFile(path, write=False) as fh:
                        pos = 0
                        while pos < nbytes and not self.stop.is_set():
                            bi = first + pos // BLOCK
                            want = min(BLOCK, nbytes - pos)
                            t0 = time.perf_counter()
                            try:
                                n = fh.read(buf, want)
                            except OSError as e:
                                res["read_errors"] += 1
                                res["bad_sectors"] += want // SECTOR
                                if res["first_bad"] is None:
                                    res["first_bad"] = bi * BLOCK
                                self.log(f"READ ERROR at {fmt_size(bi * BLOCK)}: {e}")
                                pos += want
                                checked += want
                                continue
                            io_time += time.perf_counter() - t0
                            got = buf.get(n)
                            exp = pat.block(bi)[:want]
                            if got != exp:
                                self._diagnose(got, exp, bi, pat, res)
                            else:
                                res["verified"] += want
                            pos += want
                            checked += want
                            now = time.perf_counter()
                            if now - last_ui > 0.25:
                                last_ui = now
                                spd = checked / io_time / 1e6 if io_time else 0
                                eta = (written - checked) / (spd * 1e6) if spd else 0
                                vfrac = checked / max(written, 1)
                                self.progress(0.5 + 0.5 * vfrac,
                                              f"Verifying {fmt_size(checked)} / {fmt_size(written)}"
                                              f"   {spd:.1f} MB/s   ETA {fmt_eta(eta)}"
                                              f"   bad sectors: {res['bad_sectors']}")
                                self.bar("verify", vfrac,
                                         f"{vfrac * 100:5.1f}%   {fmt_size(checked)} / "
                                         f"{fmt_size(written)}   {spd:.1f} MB/s   "
                                         f"ETA {fmt_eta(eta)}   bad: {res['bad_sectors']}")
                except OSError as e:
                    res["read_errors"] += 1
                    self.log(f"Cannot open {path}: {e}")
            if self.stop.is_set():
                res["aborted"] = True
            res["read_speed"] = checked / io_time / 1e6 if io_time else 0
            vfrac = checked / max(written, 1)
            self.bar("verify", vfrac,
                     f"{vfrac * 100:5.1f}%   {fmt_size(checked)} / {fmt_size(written)}   "
                     f"{res['read_speed']:.1f} MB/s   bad: {res['bad_sectors']}")
            self.log(f"Verify done: {fmt_size(checked)} read at {res['read_speed']:.1f} MB/s")
        except Exception as e:
            res["write_error"] = res["write_error"] or str(e)
            self.log(f"ERROR: {e}")
        finally:
            if buf:
                buf.free()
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


# --------------------------------------------------------------------------- #
#  GUI
# --------------------------------------------------------------------------- #
class App(tk.Tk):
    COLS = (("drive", "Drive", 55), ("label", "Label", 110), ("fs", "FS", 60),
            ("total", "Size", 85), ("free", "Free", 85), ("bus", "Bus", 60),
            ("model", "Model", 220), ("health", "Health", 80))

    def __init__(self):
        super().__init__()
        self.title(APP_TITLE + ("  [Administrator]" if is_admin() else ""))
        self.geometry("960x740")
        self.minsize(760, 520)
        self.q = queue.Queue()
        self.worker = None
        self.thread = None
        self.drives = {}
        self.show_all = tk.BooleanVar(value=False)
        self.mode = tk.StringVar(value="quick")
        self.quick_mb = tk.IntVar(value=1024)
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
            ttk.Label(top, text="Not admin: counters/CHKDSK limited",
                      foreground="#a15c00").pack(side="right", padx=8)

        tf = ttk.Frame(self, padding=8)
        tf.pack(fill="x")
        self.tree = ttk.Treeview(tf, columns=[c[0] for c in self.COLS], show="headings",
                                 height=6, selectmode="browse")
        for key, txt, w in self.COLS:
            self.tree.heading(key, text=txt)
            self.tree.column(key, width=w, anchor="w", stretch=(key == "model"))
        self.tree.pack(fill="x")
        self.tree.tag_configure("warn", foreground="#b00020")

        tests = ttk.LabelFrame(self, text="Tests", padding=8)
        tests.pack(fill="x", padx=8)
        self.btn_health = ttk.Button(tests, text="Health Info", command=self.do_health)
        self.btn_health.grid(row=0, column=0, padx=4, pady=2, sticky="ew")
        self.btn_surface = ttk.Button(tests, text="Surface / Fake-Capacity Test",
                                      command=self.do_surface)
        self.btn_surface.grid(row=0, column=1, padx=4, pady=2, sticky="ew")
        self.btn_chk = ttk.Button(tests, text="CHKDSK (read-only)", command=self.do_chkdsk)
        self.btn_chk.grid(row=0, column=2, padx=4, pady=2, sticky="ew")
        self.btn_stop = ttk.Button(tests, text="■ Stop", command=self.do_stop, state="disabled")
        self.btn_stop.grid(row=0, column=3, padx=4, pady=2, sticky="ew")

        opt = ttk.Frame(tests)
        opt.grid(row=1, column=0, columnspan=4, sticky="w", pady=(6, 0))
        ttk.Label(opt, text="Surface test size:").pack(side="left")
        ttk.Radiobutton(opt, text="Quick", value="quick", variable=self.mode).pack(side="left", padx=(8, 2))
        ttk.Spinbox(opt, from_=64, to=1048576, increment=256, width=8,
                    textvariable=self.quick_mb).pack(side="left")
        ttk.Label(opt, text="MB  (speed + basic check)").pack(side="left", padx=(2, 12))
        ttk.Radiobutton(opt, text="Full: write until disk full (detects fake capacity)",
                        value="full", variable=self.mode).pack(side="left")
        for i in range(4):
            tests.columnconfigure(i, weight=1)

        pf = ttk.Frame(self, padding=(8, 6))
        pf.pack(fill="x")
        self.pbar = ttk.Progressbar(pf, maximum=1.0)
        self.pbar.pack(fill="x")
        self.status = ttk.Label(pf, text="Ready")
        self.status.pack(fill="x", pady=(4, 0))

        # Per-phase bars for the surface test
        ph = ttk.Frame(pf)
        ph.pack(fill="x", pady=(6, 0))
        self.phase_bars = {}
        for row, (key, title) in enumerate((("write", "Write"), ("verify", "Verify"))):
            ttk.Label(ph, text=title, width=7).grid(row=row, column=0, sticky="w")
            b = ttk.Progressbar(ph, maximum=1.0)
            b.grid(row=row, column=1, sticky="ew", pady=1)
            lbl = ttk.Label(ph, text="", width=58, font=("Consolas", 9))
            lbl.grid(row=row, column=2, sticky="w", padx=(8, 0))
            self.phase_bars[key] = (b, lbl)
        ph.columnconfigure(1, weight=1)

        self.verdict = tk.Label(self, text="", font=("Segoe UI", 11, "bold"), anchor="w",
                                padx=10, pady=6)
        self.verdict.pack(fill="x", padx=8)

        lf = ttk.Frame(self, padding=(8, 0, 8, 8))
        lf.pack(fill="both", expand=True)
        self.logbox = ScrolledText(lf, height=12, font=("Consolas", 9), wrap="word")
        self.logbox.pack(fill="both", expand=True)
        bar = ttk.Frame(lf)
        bar.pack(fill="x", pady=(4, 0))
        ttk.Button(bar, text="Clear log", command=lambda: self.logbox.delete("1.0", "end")).pack(side="left")
        ttk.Button(bar, text="Copy log", command=self._copy_log).pack(side="left", padx=6)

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

    def _selected(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showwarning(APP_TITLE, "Select a drive first.")
            return None
        return self.drives.get(sel[0])

    def _set_running(self, running):
        st = "disabled" if running else "normal"
        for b in (self.btn_health, self.btn_surface, self.btn_chk):
            b.config(state=st)
        self.btn_stop.config(state="normal" if running else "disabled")

    def _start(self, fn, *args, kind=""):
        self.worker = Worker(self.q)
        self._set_running(True)
        self.pbar.config(value=0)
        self._reset_phase_bars()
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
                elif msg[0] == "bar":
                    b, lbl = self.phase_bars[msg[1]]
                    b.config(value=msg[2])
                    lbl.config(text=msg[3])
                elif msg[0] == "progress":
                    if msg[1] is not None:
                        self.pbar.config(value=msg[1])
                    self.status.config(text=msg[2])
                elif msg[0] == "drives":
                    self._fill_tree(msg[1])
                elif msg[0] == "done":
                    self._finish(msg[1], msg[2])
        except queue.Empty:
            pass
        self.after(100, self._poll)

    def _reset_phase_bars(self):
        for b, lbl in self.phase_bars.values():
            b.config(value=0)
            lbl.config(text="")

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
                                   readonly=p.get("ReadOnly"))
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
        free = free_bytes(f"{d['letter']}:\\")
        fill = self.mode.get() == "full"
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
               "Existing files are NOT touched; only free space is used, and the test "
               "files are deleted afterwards.\n\n"
               "Note: a fake/counterfeit drive can corrupt existing files when it "
               "is filled. Back up anything important first.")
        if not messagebox.askyesno(APP_TITLE, msg):
            return
        self.log(f"=== Surface test {d['letter']}: "
                 f"{'fill until disk full' if fill else fmt_size(size)} ===")
        self._start("surface_test", d["letter"], size, fill, kind="surface")

    def do_stop(self):
        if self.worker:
            self.worker.stop.set()
            self.status.config(text="Stopping ...")

    # ---- results ----
    def _finish(self, kind, res):
        self._set_running(False)
        self.pbar.config(value=1.0)
        if res is None:
            self.status.config(text="Finished with errors")
            return
        if kind == "surface":
            self._surface_verdict(res)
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

    def _surface_verdict(self, r):
        speeds = f"Write {r['write_speed']:.1f} MB/s · Read {r['read_speed']:.1f} MB/s"
        self.log(f"Result: written {fmt_size(r['written'])}, verified OK {fmt_size(r['verified'])}, "
                 f"bad sectors {r['bad_sectors']}, aliased {r['aliased']}, read errors "
                 f"{r['read_errors']}. {speeds}")
        if r["aliased"] > 0:
            real = fmt_size(r["verified"])
            self._show_verdict(f"✖ FAKE CAPACITY: data wraps around. Only {real} of "
                               f"{fmt_size(r['written'])} written survived. {speeds}", "bad")
            self.log(f">>> FAKE / COUNTERFEIT DRIVE: {fmt_size(r['written'])} written but only "
                     f"{real} read back correctly (first error at "
                     f"{fmt_size(r['first_bad'])}). Real capacity is about {real} plus "
                     "the space already in use. Don't trust it.")
        elif r["bad_sectors"] or r["read_errors"] or r["write_error"]:
            where = fmt_size(r["first_bad"]) if r["first_bad"] is not None else "n/a"
            self._show_verdict(f"✖ FAILED: {r['bad_sectors']} bad sectors, {r['read_errors']} read "
                               f"errors{', write error' if r['write_error'] else ''} "
                               f"(first at {where}). {speeds}", "bad")
            self.log(">>> Drive is unreliable. Copy the data off and replace it.")
        elif r["aborted"]:
            self._show_verdict(f"Stopped. {fmt_size(r['verified'])} verified OK so far. {speeds}", "warn")
        else:
            full = " (filled to disk full)" if r.get("disk_full") else ""
            self._show_verdict(f"✔ PASS: {fmt_size(r['verified'])} written and verified{full}, "
                               f"no errors. {speeds}", "ok")
        self.status.config(text="Surface test finished")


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
