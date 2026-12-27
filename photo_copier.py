#!/usr/bin/env python3
"""
DVD Photo Copier for Windows 10 and 11.

Watches the CD/DVD drives. When a disc is inserted, every photo on it is
copied to the folder you chose (for example an SSD), keeping the folder
layout of the disc. When the disc is removed, the program is ready for the
next one. Several disc readers are handled at the same time, one copy
thread per disc. The window shows how many copies are running and how many
photos each disc has copied so far.

Mounted disc images (.iso files, often app installers) are ignored. Windows
shows a notification, using icon.png, whenever a disc leaves the drive.

Standard library only, so there is nothing to pip install.

Usage:
    python photo_copier.py "E:\\Photos"        watch for discs, copy to E:\\Photos
    python photo_copier.py                     reuse the folder saved last time
    python photo_copier.py "E:\\Photos" --source F:\\
                                               copy one folder or drive now and exit
"""

import argparse
import ctypes
import errno
import json
import logging
import os
import queue
import shutil
import string
import subprocess
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path

PHOTO_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff",
    ".heic", ".heif", ".webp",
    # camera raw formats
    ".cr2", ".cr3", ".nef", ".arw", ".dng", ".orf", ".rw2", ".raf", ".srw",
}

DRIVE_CDROM = 5          # GetDriveTypeW result for optical drives
POLL_SECONDS = 3         # how often the drives are checked

ICON_PATH = Path(__file__).resolve().parent / "icon.png"
APP_DIR = Path(os.environ.get("APPDATA", str(Path.home()))) / "DvdPhotoCopier"
CONFIG_PATH = APP_DIR / "config.json"
LOG_PATH = APP_DIR / "copier.log"

# Serialises the choice of file names, so two discs copying at once never pick the same name.
_reserve_lock = threading.Lock()


# ---------------------------------------------------------------- status display

class StatusBoard:
    """
    Shows every disc's copy progress at the bottom of the window. Log lines
    print above it, and the block is redrawn every second.

    Copy threads never write to the console. They only update counts here,
    and log lines go into a queue. One printer thread does all the printing,
    so a slow or paused console (for example Windows "QuickEdit" when text
    is selected) cannot stop the copies.

    The block uses ANSI codes, which Windows 10 supports. If the output is
    not a terminal (for example it is redirected to a file), only the log
    lines are printed.
    """

    def __init__(self, stream):
        self.stream = stream
        self.live = bool(getattr(stream, "isatty", lambda: False)())
        self.data_lock = threading.Lock()   # guards entries and drives only; never held while printing
        self.entries = {}     # key -> dict: where, label, total, copied, skipped, failed, state
        self.drives = {}      # drive root -> disc signature, or None when the drive is empty
        self.messages = queue.Queue()   # log lines waiting to be printed (None = stop)
        self.drawn = 0        # number of status lines currently on screen
        self.printer = None
        if self.live and sys.platform == "win32":
            os.system("")     # switches on ANSI codes in the Windows console

    # ---- called by copy threads and the watcher (never print here)

    def start(self, key, where, label, total):
        with self.data_lock:
            self.entries[key] = {
                "where": where, "label": label, "total": total,
                "copied": 0, "skipped": 0, "failed": 0, "state": "copying",
            }

    def update(self, key, copied, skipped, failed):
        with self.data_lock:
            entry = self.entries.get(key)
            if entry:
                entry.update(copied=copied, skipped=skipped, failed=failed)

    def set_state(self, key, state):
        with self.data_lock:
            if key in self.entries:
                self.entries[key]["state"] = state

    def set_drives(self, drives):
        with self.data_lock:
            self.drives = dict(drives)

    def prune(self, keep):
        """Remove finished entries whose disc is no longer in the drive."""
        with self.data_lock:
            for key in list(self.entries):
                if key not in keep and self.entries[key]["state"] != "copying":
                    del self.entries[key]

    def write(self, text):
        """Queue a log line for printing above the status block. Never blocks on the console."""
        self.messages.put(text)

    # ---- printer thread (the only code that writes to the console)

    def start_printer(self):
        self.printer = threading.Thread(target=self._print_loop, name="status printer", daemon=True)
        self.printer.start()

    def close(self):
        """Print what is still queued, then leave the final status on screen."""
        self.messages.put(None)
        if self.printer:
            self.printer.join(timeout=10)

    def _print_loop(self):
        while True:
            try:
                item = self.messages.get(timeout=1)
            except queue.Empty:
                item = ""     # nothing new: just redraw so the counts move
            if item is None:
                self._clear()
                self._draw()
                return
            self._clear()
            if item:
                self.stream.write(item + "\n")
            self._draw()

    def _clear(self):
        if self.live and self.drawn:
            self.stream.write(f"\033[{self.drawn}A\033[J")  # move up over the block and erase it
        self.drawn = 0

    def _draw(self):
        with self.data_lock:
            lines = self._lines()
        if self.live:
            for line in lines:
                self.stream.write(line + "\n")
            self.drawn = len(lines)
        self.stream.flush()

    def _lines(self):
        running = sum(1 for e in self.entries.values() if e["state"] == "copying")
        with_disc = sum(1 for signature in self.drives.values() if signature is not None)
        lines = [f"Copy processes running: {running}    Disc readers: {len(self.drives)} ({with_disc} with a disc)"]
        if not self.entries:
            lines.append("  No discs being copied. Insert a disc.")
        for e in self.entries.values():
            lines.append(
                f"  {e['where']:<6} {e['label'][:18]:<18} {e['state']:<8} "
                f"{e['copied']:>5} of {e['total']:<5} copied   skipped {e['skipped']}   failed {e['failed']}"
            )
        return lines


BOARD = StatusBoard(sys.stdout)


class BoardHandler(logging.Handler):
    """Sends log lines through the status board so they don't break the status block."""

    def emit(self, record):
        try:
            BOARD.write(self.format(record))
        except Exception:
            self.handleError(record)


# ---------------------------------------------------------------- logging

def setup_logging():
    APP_DIR.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger("dvd_photo_copier")
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")

    console = BoardHandler()
    console.setFormatter(fmt)
    log.addHandler(console)

    file_handler = logging.FileHandler(LOG_PATH, encoding="utf-8")
    file_handler.setFormatter(fmt)
    log.addHandler(file_handler)
    return log


# ---------------------------------------------------------------- config

def load_config():
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_config(config):
    APP_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(config, indent=2), encoding="utf-8")


# ---------------------------------------------------------------- notifications

# The texts arrive as environment variables, so a disc name can never run as a command.
NOTIFY_SCRIPT = """
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
$n = New-Object System.Windows.Forms.NotifyIcon
$n.Icon = [System.Drawing.SystemIcons]::Information
try {
    $picture = New-Object System.Drawing.Bitmap $env:COPIER_ICON
    $small = New-Object System.Drawing.Bitmap $picture, 64, 64
    $n.Icon = [System.Drawing.Icon]::FromHandle($small.GetHicon())
} catch {}
$n.Visible = $true
$n.ShowBalloonTip(8000, $env:COPIER_TITLE, $env:COPIER_TEXT, 'Info')
Start-Sleep -Seconds 9
$n.Dispose()
"""


def notify(title, text, log):
    """Show a Windows notification without waiting for it."""
    if sys.platform != "win32":
        return
    env = dict(os.environ, COPIER_TITLE=title, COPIER_TEXT=text, COPIER_ICON=str(ICON_PATH))
    try:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", NOTIFY_SCRIPT],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except OSError as err:
        log.warning("Could not show a notification: %s", err)


# ---------------------------------------------------------------- Windows drive handling

def optical_drives():
    """Return the root of every CD/DVD drive, e.g. 'E:\\'. Windows only."""
    if sys.platform != "win32":
        return []
    kernel32 = ctypes.windll.kernel32
    mask = kernel32.GetLogicalDrives()
    drives = []
    for index, letter in enumerate(string.ascii_uppercase):
        if mask & (1 << index):
            root = f"{letter}:\\"
            if kernel32.GetDriveTypeW(root) == DRIVE_CDROM and not is_virtual_drive(root):
                drives.append(root)
        else:
            _virtual_drives.pop(f"{letter}:\\", None)   # a different drive may get this letter later
    return drives


IOCTL_STORAGE_QUERY_PROPERTY = 0x2D1400
BUS_TYPE_OFFSET = 28                 # position of BusType in STORAGE_DEVICE_DESCRIPTOR
VIRTUAL_BUS_TYPES = {14, 15}         # BusTypeVirtual, BusTypeFileBackedVirtual
_virtual_drives = {}                 # drive root -> bool, for drives that answered


def descriptor_is_virtual(data):
    """Read a STORAGE_DEVICE_DESCRIPTOR. Windows mounts .iso files on a "Msft Virtual DVD-ROM"."""
    bus_type = int.from_bytes(data[BUS_TYPE_OFFSET:BUS_TYPE_OFFSET + 4], "little")
    return bus_type in VIRTUAL_BUS_TYPES or b"virtual dvd-rom" in data.lower()


def is_virtual_drive(root):
    """True when this drive letter is a mounted disc image, such as an app installer."""
    if root in _virtual_drives:
        return _virtual_drives[root]
    kernel32 = drive_api()
    # Access 0 is enough to ask about the drive, and works while it is empty.
    handle = kernel32.CreateFileW("\\\\.\\" + root[:2], 0, FILE_SHARE_READ_WRITE, None, OPEN_EXISTING, 0, None)
    if not handle or handle == INVALID_HANDLE:
        return False
    try:
        query = ctypes.create_string_buffer(12)      # all zero: standard query for the device descriptor
        answer = ctypes.create_string_buffer(1024)
        returned = wintypes.DWORD()
        if not kernel32.DeviceIoControl(handle, IOCTL_STORAGE_QUERY_PROPERTY, query, len(query),
                                        answer, len(answer), ctypes.byref(returned), None):
            return False
        _virtual_drives[root] = descriptor_is_virtual(answer.raw[:returned.value])
        return _virtual_drives[root]
    finally:
        kernel32.CloseHandle(handle)


def disc_signature(root):
    """
    Return (label, serial) when a disc is readable in this drive, else None.
    The volume name and serial change from disc to disc, so this tells
    a new disc apart from the one that is already in the drive.
    """
    if sys.platform != "win32":
        return None
    name_buffer = ctypes.create_unicode_buffer(261)
    serial = ctypes.c_ulong()
    ok = ctypes.windll.kernel32.GetVolumeInformationW(
        root, name_buffer, 261, ctypes.byref(serial), None, None, None, 0
    )
    if not ok:
        return None  # tray empty, or the disc is still spinning up
    return (name_buffer.value, serial.value)


IOCTL_STORAGE_EJECT_MEDIA = 0x2D4808
GENERIC_READ = 0x80000000
FILE_SHARE_READ_WRITE = 0x00000001 | 0x00000002
OPEN_EXISTING = 3
INVALID_HANDLE = ctypes.c_void_p(-1).value


def drive_api():
    """kernel32 with the argument types set, so 64-bit handles are not cut short."""
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.DeviceIoControl.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
        wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel32


def eject_disc(root, log):
    """Open the disc tray of the drive at root (e.g. 'E:\\'). Windows only. Returns True on success."""
    if sys.platform != "win32":
        return False
    kernel32 = drive_api()

    # Opening the drive as \\.\E: gives a handle that can send the eject command.
    handle = kernel32.CreateFileW(
        "\\\\.\\" + root[:2], GENERIC_READ, FILE_SHARE_READ_WRITE, None, OPEN_EXISTING, 0, None
    )
    if not handle or handle == INVALID_HANDLE:
        log.warning("Could not open drive %s to eject it (error %d).", root, kernel32.GetLastError())
        return False
    try:
        returned = wintypes.DWORD()
        ok = kernel32.DeviceIoControl(handle, IOCTL_STORAGE_EJECT_MEDIA, None, 0, None, 0,
                                      ctypes.byref(returned), None)
        if not ok:
            log.warning("Eject command failed for %s (error %d).", root, kernel32.GetLastError())
        return bool(ok)
    finally:
        kernel32.CloseHandle(handle)


# ---------------------------------------------------------------- copying

class CopyStopped(Exception):
    """The whole copy has to stop. The message says why."""


def find_photos(source_root, errors=None):
    """Yield the photos. Folders that cannot be read are added to errors, if a list is given."""
    onerror = errors.append if errors is not None else None
    for dirpath, _dirnames, filenames in os.walk(source_root, onerror=onerror):
        for name in filenames:
            if Path(name).suffix.lower() in PHOTO_EXTENSIONS:
                yield Path(dirpath) / name


def safe_folder_name(text):
    cleaned = "".join(ch for ch in text if ch not in '<>:"/\\|?*').strip(" .")
    return cleaned or "Disc"


def target_for(dest_folder, src, source_root):
    """
    Where a photo should go. Returns None when an identical file is already
    there, so running the same disc twice does not make duplicates. If a
    different file has the same name, the new one gets a number added.

    The name is claimed right away with an empty placeholder file, so two
    discs copying at the same time cannot choose the same name.
    """
    relative = src.relative_to(source_root)
    size = src.stat().st_size
    with _reserve_lock:
        candidate = dest_folder / relative
        counter = 1
        while candidate.exists():
            if candidate.stat().st_size == size:
                return None
            candidate = candidate.with_name(f"{relative.stem} ({counter}){relative.suffix}")
            counter += 1
        candidate.parent.mkdir(parents=True, exist_ok=True)
        open(candidate, "xb").close()
        return candidate


def copy_photos(photos, source_root, dest_root, disc_label, log, stop_event, key):
    """
    Copy the photos from source_root into dest_root/<disc label>/.
    Returns (copied, skipped, failed). Stops early if stop_event is set.
    The status board is updated after every file.
    """
    dest_folder = dest_root / safe_folder_name(disc_label)
    copied = skipped = failed = 0

    for src in photos:
        if stop_event.is_set():
            break
        target = None
        finished = False
        try:
            target = target_for(dest_folder, src, source_root)
            if target is None:
                skipped += 1
                continue
            # Copy under a temporary name first, so a half-copied file
            # (for example if the SSD is unplugged) never looks complete.
            partial = target.with_name(target.name + ".part")
            try:
                shutil.copy2(src, partial)
                os.replace(partial, target)
            finally:
                if partial.exists():
                    partial.unlink()
            finished = True
            copied += 1
        except OSError as err:
            failed += 1
            # Stop with one clear reason instead of failing every remaining photo.
            if not os.path.isdir(source_root):
                raise CopyStopped("The disc came out before copying finished. Put it back in to continue.")
            if err.errno == errno.ENOSPC:
                raise CopyStopped("The drive you are saving to is full.")
            if not dest_root.is_dir():
                raise CopyStopped("The save folder is not available. Is its drive connected?")
            log.error("Could not copy %s: %s", src, err)
        finally:
            # Remove the empty placeholder if this file did not finish.
            if target is not None and not finished and target.exists():
                try:
                    target.unlink()
                except OSError:
                    pass
            BOARD.update(key, copied, skipped, failed)

    return copied, skipped, failed


def process_disc(source_root, dest_root, label, log, stop_event, eject=False, where=None):
    label = label or "Disc"
    key = str(source_root)
    where = where or source_root.name or key

    log.info("Disc '%s' found at %s - scanning for photos...", label, source_root)
    started = time.time()
    unreadable = []
    photos = list(find_photos(source_root, unreadable))
    BOARD.start(key, where, label, len(photos))
    for err in unreadable:
        log.error("Could not read %s: %s", err.filename, err.strerror)
    if unreadable:
        log.warning("Some folders on '%s' could not be read, so it will stay in the drive.", label)

    if not photos:
        BOARD.set_state(key, "failed" if unreadable else "no photos")
        log.info("No photos found on this disc.")
        return

    try:
        copied, skipped, failed = copy_photos(photos, source_root, dest_root, label, log, stop_event, key)
    except CopyStopped as err:
        BOARD.set_state(key, "failed")
        log.error("Copying '%s' stopped. %s", label, err)
        notify(f"Copying {label} stopped", str(err), log)
        return
    failed += len(unreadable)

    if stop_event.is_set():
        BOARD.set_state(key, "stopped")
        log.warning("Stopped before '%s' finished. The disc was not ejected.", label)
        return

    log.info(
        "Done in %.0fs: %d copied, %d already on the SSD, %d failed. Saved in %s",
        time.time() - started, copied, skipped, failed, dest_root / safe_folder_name(label),
    )

    if failed:
        # Keep the disc in so it can be retried, rather than ejecting it.
        BOARD.set_state(key, "failed")
        log.warning("%d files or folders failed. Take the disc out and put it back in to retry them.", failed)
        return

    BOARD.set_state(key, "done")
    if eject and str(source_root) in optical_drives():
        if eject_disc(str(source_root), log):
            BOARD.set_state(key, "ejected")
            log.info("Disc ejected. Insert the next one.")


# ---------------------------------------------------------------- main loop

def watch(dest_root, log, eject=False):
    log.info("Watching for discs. Saving photos to %s. Press Ctrl+C to stop.", dest_root)
    handled = {}          # drive root -> signature of the disc already copied or being copied
    workers = []          # one copy thread per disc
    stop_event = threading.Event()
    dest_available = True

    try:
        while True:
            available = destination_ready(dest_root)
            if available != dest_available:
                if available:
                    log.info("Destination %s is available again.", dest_root)
                else:
                    log.warning("Destination %s is not available. Connect the SSD. Discs will wait.", dest_root)
                dest_available = available

            current = {root: disc_signature(root) for root in optical_drives()}
            BOARD.set_drives(current)

            if available:
                for root, signature in current.items():
                    if signature is None or handled.get(root) == signature:
                        continue
                    handled[root] = signature
                    worker = threading.Thread(
                        target=process_disc,
                        args=(Path(root), dest_root, signature[0], log, stop_event, eject),
                        kwargs={"where": root[:2]},
                        name=f"copy {root}",
                    )
                    worker.start()
                    workers.append(worker)

            # Forget discs that were removed, so the same disc is handled again if reinserted.
            for root in list(handled):
                if current.get(root) is None:
                    label = handled.pop(root)[0] or "Disc"
                    log.info("'%s' is out of drive %s", label, root[:2])
                    notify(f"{label} ejected", "Insert the next disc.", log)
            BOARD.prune({str(Path(root)) for root, signature in current.items() if signature is not None})

            workers = [w for w in workers if w.is_alive()]
            time.sleep(POLL_SECONDS)
    finally:
        # On Ctrl+C: finish the file being copied, leave no half-written files, then exit.
        stop_event.set()
        if any(w.is_alive() for w in workers):
            log.info("Waiting for running copies to stop...")
        for worker in workers:
            worker.join()


def destination_ready(dest_root):
    """True when the destination exists or can be created, i.e. its drive (the SSD) is connected."""
    if dest_root.is_dir():
        return True
    if not dest_root.parent.is_dir():
        return False
    try:
        dest_root.mkdir(exist_ok=True)
        return True
    except OSError:
        return False


def resolve_destination(arg_dest, config, log):
    dest = arg_dest or config.get("destination")
    if not dest:
        log.error("No destination folder given. Example: python photo_copier.py \"E:\\\\Photos\"")
        sys.exit(1)
    return Path(dest)


def main():
    parser = argparse.ArgumentParser(description="Copy photos from inserted DVDs to a folder (e.g. an SSD).")
    parser.add_argument("dest", nargs="?", help="folder to save photos in, e.g. E:\\Photos (saved for next time)")
    parser.add_argument("--source", help="copy this folder or drive once and exit, instead of watching discs")
    parser.add_argument("--no-eject", action="store_true", help="leave discs in the drive when copying is done")
    args = parser.parse_args()
    eject = not args.no_eject

    log = setup_logging()
    BOARD.start_printer()
    config = load_config()
    dest_root = resolve_destination(args.dest, config, log)

    if args.dest and config.get("destination") != args.dest:
        config["destination"] = args.dest
        save_config(config)

    try:
        if args.source:
            source_root = Path(args.source)
            if not source_root.is_dir():
                log.error("Source %s is not a folder.", source_root)
                return 1
            if not destination_ready(dest_root):
                log.error("Destination %s is not available. Connect the SSD and try again.", dest_root)
                return 1
            process_disc(source_root, dest_root, source_root.name or source_root.drive or "Copy",
                         log, threading.Event(), eject)
            return 0

        if sys.platform != "win32":
            log.error("Disc watching needs Windows. Use --source to copy a folder on this system.")
            return 1
        watch(dest_root, log, eject)
    except KeyboardInterrupt:
        log.info("Stopped.")
    finally:
        BOARD.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
