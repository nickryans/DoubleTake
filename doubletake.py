#!/usr/bin/env python3
"""
raw_jpeg_gui.py — desktop app for finding in-camera JPEGs that duplicate a RAW.

Self-contained: stdlib + tkinter only, no pip install, no second file needed.
Double-click it, or run:  python raw_jpeg_gui.py

Two tabs:
  Find duplicates   Scan a drive, see the verdicts, move the safe ones to a
                    quarantine folder. Nothing is ever deleted.
  Compare metadata  Diff an in-camera JPEG against its Lightroom export to see
                    exactly what the export drops. Needs exiftool installed.

Safety rules (identical to the CLI version):
  * A JPEG is only a candidate if a RAW of the same name is in the SAME folder.
  * JPEGs written by Adobe software are detected and never touched.
  * Candidates are MOVED to quarantine, never deleted.
"""

from __future__ import annotations

import argparse
import csv
import glob
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

try:
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox
    from tkinter import font as tkfont
    TK_AVAILABLE = True
except ImportError:  # headless box, or a Python built without Tk
    TK_AVAILABLE = False

    class _NoTk:
        """
        Stand-ins for the tkinter names.

        The view classes subclass tk.Canvas and ttk.Frame, and a class
        statement is executed at import time — so without these the module
        would not import at all on a Python lacking Tk, and the person would
        see a NameError instead of main()'s instructions for installing it.
        Each attribute is a fresh empty class, which is enough to be used as
        a base. Nothing here is ever instantiated.
        """

        def __getattr__(self, name):
            return type(name, (object,), {})

    tk = ttk = filedialog = messagebox = tkfont = _NoTk()


# ==========================================================================
# Configuration — shared by both tabs
# ==========================================================================

RAW_EXT = {
    ".arw", ".sr2", ".srf",          # Sony
    ".cr2", ".cr3", ".crw",          # Canon
    ".nef", ".nrw",                  # Nikon
    ".raf",                          # Fujifilm
    ".orf",                          # Olympus / OM
    ".rw2",                          # Panasonic
    ".pef", ".dng",                  # Pentax / Adobe + Leica, Ricoh
    ".srw",                          # Samsung
    ".3fr", ".iiq",                  # Hasselblad / Phase One
}

JPEG_EXT = {".jpg", ".jpeg"}

# Strings that appear only in a JPEG written by Adobe software.
# Deliberately NOT bare b"Adobe" — that matches the AdobeRGB ICC profile
# embedded in a perfectly ordinary in-camera JPEG.
ADOBE_MARKERS = (
    b"Lightroom",
    b"Adobe Photoshop",
    b"Camera Raw",
    b"Adobe Bridge",
    b"Adobe Illustrator",
)

# EXIF and XMP live at the head of a JPEG, so this never touches image data.
PROBE_BYTES = 64 * 1024

QUARANTINE_NAME = "_QUARANTINE_camera_jpegs"

# Set once at startup by setup_styles(); tk.Text does not follow the system
# appearance on its own, so we have to colour it by hand.
DARK_MODE = False

# Treeview gets slow past a few thousand rows; the CSV always has everything.
MAX_ROWS_SHOWN = 2000


class Cancelled(Exception):
    """Raised inside the worker thread when the user hits Cancel."""


# --------------------------------------------------------------------------
# Progress and time estimates
# --------------------------------------------------------------------------

class Rate:
    """
    Tracks throughput and estimates time remaining.

    Disk speed varies a lot between a folder of 40 MB RAWs and one of small
    JPEGs, so a raw done/elapsed figure jumps around and reads as unreliable.
    This smooths the rate with an exponential moving average and only samples
    twice a second, which keeps the estimate steady enough to trust.
    """

    def __init__(self, warmup: float = 2.0):
        now = time.monotonic()
        self.start = now
        self.warmup = warmup
        self.rate = None          # items per second, smoothed
        self._last_t = now
        self._last_n = 0

    def update(self, done: int) -> None:
        now = time.monotonic()
        dt = now - self._last_t
        if dt < 0.5:
            return
        inst = (done - self._last_n) / dt
        self.rate = inst if self.rate is None else 0.7 * self.rate + 0.3 * inst
        self._last_t, self._last_n = now, done

    def eta(self, done: int, total: int | None):
        """Seconds remaining, or None if there is not enough to go on yet."""
        if not total or done >= total:
            return None
        if time.monotonic() - self.start < self.warmup:
            return None
        if not self.rate or self.rate <= 0:
            return None
        return (total - done) / self.rate

    def elapsed(self) -> float:
        return time.monotonic() - self.start


def fmt_duration(seconds) -> str:
    """A rough, readable duration. Deliberately vague — these are estimates."""
    if seconds is None:
        return ""
    if seconds < 10:
        return "almost done"
    if seconds < 60:
        return f"about {int(round(seconds / 10.0)) * 10}s left"
    minutes = seconds / 60.0
    if minutes < 2:
        return "about a minute left"
    if minutes < 60:
        return f"about {int(round(minutes))} min left"
    hours = minutes / 60.0
    if hours < 10:
        return f"about {hours:.1f} hr left"
    return f"about {int(round(hours))} hr left"


def fmt_progress(label: str, done: int, total=None, eta=None) -> str:
    """One status line: what it is doing, how far in, how long left."""
    if total:
        text = f"{label}  {done:,} / {total:,}"
    else:
        text = f"{label}  {done:,}"
    tail = fmt_duration(eta)
    return f"{text}   ·   {tail}" if tail else text


# ==========================================================================
# Scanning logic (no tkinter in here — testable on its own)
# ==========================================================================

def human(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:,.1f} {unit}"
        size /= 1024
    return f"{size:,.1f} TB"


def written_by_adobe(path: Path) -> bool:
    """True if this JPEG looks like it came out of Lightroom or Photoshop."""
    try:
        with path.open("rb") as fh:
            head = fh.read(PROBE_BYTES)
    except OSError:
        # Unreadable: call it Adobe-written so it is never a delete candidate.
        return True
    return any(marker in head for marker in ADOBE_MARKERS)


def safe_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def walk_folders(root: Path, recursive: bool):
    """Yield (folder, filenames) for `root`, optionally descending into it."""
    if recursive:
        for dirpath, dirnames, filenames in os.walk(root):
            # Never descend into our own quarantine, or hidden folders.
            dirnames[:] = [d for d in dirnames
                           if d != QUARANTINE_NAME and not d.startswith(".")]
            yield dirpath, filenames
    else:
        try:
            names = [e.name for e in os.scandir(root) if e.is_file()]
        except OSError:
            names = []
        yield str(root), names


def scan_tree(root: Path, on_progress=None, stop_event=None,
              recursive: bool = True, on_file=None) -> dict:
    """
    Pair JPEGs with RAW siblings in `root` and return the four verdicts.

    recursive=False looks only at files directly inside `root`, ignoring
    every subfolder.

    on_progress(phase, done, total) is called periodically so a GUI can show
    progress; total is None during indexing, where the finish line is not yet
    known, and a real number while reading JPEGs, which is the slow part.
    on_file() fires once per JPEG read, letting a caller running many folders
    keep one overall count.
    stop_event is a threading.Event; set it to abort with Cancelled.
    """
    def check_stop():
        if stop_event is not None and stop_event.is_set():
            raise Cancelled()

    # --- pass 1: index every RAW and JPEG by (folder, stem) ---------------
    buckets: dict[tuple[str, str], dict[str, list[Path]]] = {}
    seen = 0

    for dirpath, filenames in walk_folders(root, recursive):
        check_stop()
        for name in filenames:
            ext = os.path.splitext(name)[1].lower()
            if ext not in RAW_EXT and ext not in JPEG_EXT:
                continue
            path = Path(dirpath) / name
            key = (dirpath, path.stem.lower())
            bucket = buckets.setdefault(key, {"raw": [], "jpeg": []})
            bucket["raw" if ext in RAW_EXT else "jpeg"].append(path)
            seen += 1
            if on_progress and seen % 500 == 0:
                on_progress("Indexing", seen, None)

    if on_progress:
        on_progress("Indexing", seen, None)

    # Reading JPEG headers dominates the runtime, so that count is the one
    # worth measuring against.
    total_jpegs = sum(len(b["jpeg"]) for b in buckets.values())

    # --- pass 2: classify -------------------------------------------------
    result = {
        "candidates": [],   # in-camera JPEG with a RAW master — safe to remove
        "orphans": [],      # JPEG with no RAW sibling — the only copy
        "adobe": [],        # written by Adobe — this is an export
        "raw_only": [],     # RAW with no JPEG — informational
        "root": root,
        "recursive": recursive,
    }

    checked = 0
    for (_folder, _stem), files in buckets.items():
        check_stop()
        raws, jpegs = files["raw"], files["jpeg"]

        if raws and not jpegs:
            result["raw_only"].extend(raws)
            continue

        for jpeg in jpegs:
            if written_by_adobe(jpeg):
                result["adobe"].append((jpeg, safe_size(jpeg)))
            elif not raws:
                result["orphans"].append((jpeg, safe_size(jpeg)))
            else:
                result["candidates"].append((jpeg, safe_size(jpeg), raws[0]))
            checked += 1
            if on_file:
                on_file()
            if on_progress and checked % 50 == 0:
                on_progress("Reading JPEGs", checked, total_jpegs)

    if on_progress:
        on_progress("Done", checked, total_jpegs)
    return result


def totals(result: dict) -> dict:
    return {
        "candidates": (len(result["candidates"]),
                       sum(s for _, s, _ in result["candidates"])),
        "orphans": (len(result["orphans"]),
                    sum(s for _, s in result["orphans"])),
        "adobe": (len(result["adobe"]),
                  sum(s for _, s in result["adobe"])),
        "raw_only": (len(result["raw_only"]), 0),
    }


def write_report(report_path: Path, result: dict) -> None:
    with report_path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["verdict", "path", "size_bytes", "size_human",
                    "paired_raw", "reason"])
        for jpeg, size, raw in result["candidates"]:
            w.writerow(["REMOVE", jpeg, size, human(size), raw,
                        "in-camera JPEG, RAW master present in same folder"])
        for jpeg, size in result["orphans"]:
            w.writerow(["KEEP", jpeg, size, human(size), "",
                        "NO RAW SIBLING - this JPEG is the only copy"])
        for jpeg, size in result["adobe"]:
            w.writerow(["KEEP", jpeg, size, human(size), "",
                        "written by Adobe software - this is an export"])
        for raw in result["raw_only"]:
            size = safe_size(raw)
            w.writerow(["INFO", raw, size, human(size), "",
                        "RAW with no matching JPEG"])


def move_to_quarantine(root: Path, dest: Path, result: dict,
                       on_progress=None, stop_event=None) -> tuple[int, int, list[str]]:
    """Move candidates into dest, mirroring folder structure."""
    moved = 0
    freed = 0
    problems: list[str] = []
    total = len(result["candidates"])

    for jpeg, size, _raw in result["candidates"]:
        if stop_event is not None and stop_event.is_set():
            break
        target = dest / jpeg.relative_to(root)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                target = target.with_name(f"{target.stem}__dup{target.suffix}")
            shutil.move(str(jpeg), str(target))
            moved += 1
            freed += size
        except OSError as exc:
            problems.append(f"{jpeg}: {exc}")
        if on_progress and moved % 25 == 0:
            on_progress("Moving files", moved, total)

    if on_progress:
        on_progress("Moving files", moved, total)
    return moved, freed, problems


# ==========================================================================
# Folder inventory — which folders still have work left in them
# ==========================================================================

STATUS_TODO = "To do"
STATUS_PENDING = "Quarantine pending"
STATUS_DONE = "Done"
STATUS_EMPTY = "No photos"

# Prefix in the table so status does not rely on colour alone.
STATUS_DOT = "\u25cf  "

# Column order for both the xlsx and the CSV fallback.
INVENTORY_COLUMNS = [
    ("folder", "Folder", 34),
    ("status", "Status", 20),
    ("reclaim_gb", "To reclaim (GB)", 16),
    ("candidates", "Camera JPEGs", 14),
    ("raws", "RAWs", 10),
    ("orphans", "Orphan JPEGs", 14),
    ("exports", "Exports", 10),
    ("quarantine", "Quarantine folder", 18),
    ("modified", "Last modified", 15),
    ("checked", "Checked", 11),
    ("notes", "Notes", 34),
    ("path", "Full path", 60),
]


def event_folders(parent: Path, depth: int = 1) -> list[Path]:
    """
    The folders to treat as one row each.

    depth=1 means every folder directly inside `parent` — the usual case,
    where each one is an event. depth=2 goes a level deeper (e.g. a year
    folder holding event folders). Hidden folders and our own quarantine
    folders are never returned.
    """
    level = [parent]
    for _ in range(max(1, depth)):
        nxt = []
        for folder in level:
            try:
                nxt.extend(
                    Path(e.path) for e in os.scandir(folder)
                    if e.is_dir()
                    and e.name != QUARANTINE_NAME
                    and not e.name.startswith(".")
                )
            except OSError:
                continue
        level = nxt
    return sorted(level, key=lambda p: str(p).lower())


def count_jpegs(folder: Path, stop_event=None, on_tick=None) -> int:
    """
    How many JPEGs are under `folder`, without opening any of them.

    This is a directory walk only — it reads names, not file contents — so it
    is far cheaper than the real pass and gives us a finish line to measure
    against. Without it the only honest progress would be "folder 1 of 4",
    which tells you nothing while a folder of 9,000 frames is being read.

    on_tick(running_count) fires as each directory is visited. A single shoot
    folder can hold tens of thousands of files on a slow external drive, so
    reporting only on completion would leave the window silent for minutes —
    indistinguishable from a hang.
    """
    n = 0
    for dirpath, dirnames, filenames in os.walk(folder):
        if stop_event is not None and stop_event.is_set():
            raise Cancelled()
        dirnames[:] = [d for d in dirnames
                       if d != QUARANTINE_NAME and not d.startswith(".")]
        n += sum(1 for name in filenames
                 if os.path.splitext(name)[1].lower() in JPEG_EXT)
        if on_tick:
            on_tick(n)
    return n


def inventory_folder(folder: Path, stop_event=None, on_file=None) -> dict:
    """
    Aggregate one folder and everything beneath it into a single record.

    Reuses the same pairing rules as the main scan, so the numbers here and
    the numbers on the Find duplicates tab always agree.
    """
    result = scan_tree(folder, stop_event=stop_event, recursive=True,
                       on_file=on_file)

    reclaim = sum(size for _, size, _ in result["candidates"])
    newest = 0.0
    for path_list in (result["raw_only"],
                      [j for j, _ in result["orphans"]],
                      [j for j, _ in result["adobe"]],
                      [j for j, _, _ in result["candidates"]]):
        for p in path_list:
            try:
                newest = max(newest, p.stat().st_mtime)
            except OSError:
                pass

    # A quarantine folder anywhere beneath this one means it has been through
    # the move step but the files have not been deleted yet.
    quarantine_files = 0
    for dirpath, dirnames, filenames in os.walk(folder):
        if Path(dirpath).name == QUARANTINE_NAME:
            quarantine_files += len(filenames)
            dirnames[:] = []
    has_quarantine = quarantine_files > 0

    n_cand = len(result["candidates"])
    total_photos = (n_cand + len(result["orphans"])
                    + len(result["adobe"]) + len(result["raw_only"]))

    if total_photos == 0 and not has_quarantine:
        status = STATUS_EMPTY
    elif n_cand > 0:
        status = STATUS_TODO
    elif has_quarantine:
        status = STATUS_PENDING
    else:
        status = STATUS_DONE

    return {
        "folder": folder.name,
        "path": str(folder),
        "status": status,
        "reclaim_gb": round(reclaim / (1024 ** 3), 2),
        "reclaim_bytes": reclaim,
        "candidates": n_cand,
        "raws": len(result["raw_only"]) + n_cand + len(result["adobe"]),
        "orphans": len(result["orphans"]),
        "exports": len(result["adobe"]),
        "quarantine": f"{quarantine_files:,} files" if has_quarantine else "—",
        "modified": (datetime.fromtimestamp(newest).strftime("%Y-%m-%d")
                     if newest else "—"),
        "checked": "",
        "notes": "",
    }


def build_inventory(parent: Path, depth: int = 1,
                    on_progress=None, stop_event=None) -> list[dict]:
    """
    Walk every event folder under `parent` and return one record each.

    Runs in two phases. The first is a cheap name-only count so we know how
    many JPEGs there are in total; the second does the real work and reports
    against that total, which is what makes a time estimate possible.

    on_progress(phase, done, total, label) where phase is "counting",
    "reading" or "done".
    """
    folders = event_folders(parent, depth)
    if not folders:
        if on_progress:
            on_progress("done", 0, 0, "")
        return []

    # --- phase 1: how much work is there? --------------------------------
    n_folders = len(folders)
    if on_progress:
        on_progress("counting", 0, n_folders, "", 0)

    grand_total = 0
    for i, folder in enumerate(folders, 1):
        if stop_event is not None and stop_event.is_set():
            raise Cancelled()

        def tick(found, _i=i, _name=folder.name):
            if on_progress:
                on_progress("counting", grand_total + found, n_folders,
                            _name, _i)

        grand_total += count_jpegs(folder, stop_event, tick)
        if on_progress:
            on_progress("counting", grand_total, n_folders, folder.name, i)

    # --- phase 2: read them ----------------------------------------------
    rows = []
    done = 0
    for folder in folders:
        if stop_event is not None and stop_event.is_set():
            raise Cancelled()

        def bump(_folder=folder):
            nonlocal done
            done += 1
            if on_progress and done % 50 == 0:
                on_progress("reading", done, grand_total, _folder.name, None)

        if on_progress:
            on_progress("reading", done, grand_total, folder.name, None)
        rows.append(inventory_folder(folder, stop_event=stop_event,
                                     on_file=bump))

    if on_progress:
        on_progress("done", grand_total, grand_total, "", None)
    return rows


# --------------------------------------------------------------------------
# Writing the inventory out
# --------------------------------------------------------------------------

STATUS_FILL = {
    STATUS_TODO:    ("FFF4E5", "8A5A00"),   # amber  - work remaining
    STATUS_PENDING: ("E8F0FB", "1B4F8A"),   # blue   - verify then delete
    STATUS_DONE:    ("E9F5EC", "1D6B35"),   # green  - finished
    STATUS_EMPTY:   ("F2F2F2", "6E6E6E"),   # grey   - nothing here
}


def write_inventory_csv(path: Path, rows: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow([head for _key, head, _width in INVENTORY_COLUMNS])
        for r in rows:
            w.writerow([r.get(key, "") for key, _h, _wd in INVENTORY_COLUMNS])


def write_inventory_xlsx(path: Path, rows: list[dict], parent: Path) -> None:
    """Formatted workbook. Raises ImportError if openpyxl is not installed."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation

    wb = Workbook()
    ws = wb.active
    ws.title = "Folders"

    head_fill = PatternFill("solid", fgColor="111111")
    head_font = Font(color="FFFFFF", bold=True, size=10)
    thin = Side(style="thin", color="DDDDDD")

    for col, (_key, head, width) in enumerate(INVENTORY_COLUMNS, 1):
        c = ws.cell(row=1, column=col, value=head)
        c.fill = head_fill
        c.font = head_font
        c.alignment = Alignment(vertical="center")
        ws.column_dimensions[get_column_letter(col)].width = width
    ws.row_dimensions[1].height = 22

    for i, r in enumerate(rows, start=2):
        for col, (key, _h, _w) in enumerate(INVENTORY_COLUMNS, 1):
            c = ws.cell(row=i, column=col, value=r.get(key, ""))
            c.border = Border(bottom=thin)
            if key == "status":
                bg, fg = STATUS_FILL.get(r["status"], ("FFFFFF", "000000"))
                c.fill = PatternFill("solid", fgColor=bg)
                c.font = Font(color=fg, bold=True, size=10)
            elif key == "reclaim_gb":
                c.number_format = "0.00"
            elif key in ("candidates", "raws", "orphans", "exports"):
                c.number_format = "#,##0"
            elif key == "path":
                c.font = Font(color="888888", size=9)

    last = len(rows) + 1
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(INVENTORY_COLUMNS))}{last}"

    # Tick-box column so he can mark folders off by hand as well.
    checked_col = next(i for i, (k, _h, _w) in enumerate(INVENTORY_COLUMNS, 1)
                       if k == "checked")
    dv = DataValidation(type="list", formula1='"Yes,No"', allow_blank=True)
    ws.add_data_validation(dv)
    dv.add(f"{get_column_letter(checked_col)}2:"
           f"{get_column_letter(checked_col)}{max(last, 2)}")

    # --- summary sheet ---
    s = wb.create_sheet("Summary")
    total_reclaim = sum(r["reclaim_bytes"] for r in rows)
    counts = {k: sum(1 for r in rows if r["status"] == k)
              for k in (STATUS_TODO, STATUS_PENDING, STATUS_DONE, STATUS_EMPTY)}

    s["A1"] = "RAW + JPEG inventory"
    s["A1"].font = Font(bold=True, size=14)
    s["A2"] = str(parent)
    s["A2"].font = Font(color="888888", size=10)
    s["A3"] = datetime.now().strftime("Generated %Y-%m-%d %H:%M")
    s["A3"].font = Font(color="888888", size=10)

    block = [
        ("", ""),
        ("Folders listed", len(rows)),
        ("", ""),
        (STATUS_TODO, counts[STATUS_TODO]),
        (STATUS_PENDING, counts[STATUS_PENDING]),
        (STATUS_DONE, counts[STATUS_DONE]),
        (STATUS_EMPTY, counts[STATUS_EMPTY]),
        ("", ""),
        ("Total still to reclaim (GB)", round(total_reclaim / (1024 ** 3), 2)),
    ]
    for i, (label, value) in enumerate(block, start=5):
        s.cell(row=i, column=1, value=label).font = Font(bold=(label != ""))
        cell = s.cell(row=i, column=2, value=value)
        if isinstance(value, float):
            cell.number_format = "0.00"
    s.column_dimensions["A"].width = 30
    s.column_dimensions["B"].width = 16

    wb.save(path)


def save_inventory(path: Path, rows: list[dict], parent: Path) -> tuple[Path, str]:
    """
    Write the inventory, preferring xlsx and falling back to CSV.

    Returns (path actually written, format name).
    """
    if path.suffix.lower() in (".xlsx", ".xlsm"):
        try:
            write_inventory_xlsx(path, rows, parent)
            return path, "xlsx"
        except ImportError:
            path = path.with_suffix(".csv")
    write_inventory_csv(path, rows)
    return path, "csv"


# ==========================================================================
# Metadata comparison (needs exiftool)
# ==========================================================================

IGNORE_TAGS = {"SourceFile", "FileName", "Directory", "FileSize",
               "FileModifyDate", "FileAccessDate", "FileInodeChangeDate",
               "FilePermissions"}

KEY_TAGS = ["Make", "Model", "LensModel", "FocalLength", "ExposureTime",
            "FNumber", "ISO", "DateTimeOriginal", "CreateDate", "Artist",
            "Copyright", "GPSLatitude", "GPSLongitude"]

EXIFTOOL_HELP = (
    "exiftool is not installed, or not on your PATH.\n\n"
    "  Windows:  winget install OliverBetz.ExifTool\n"
    "  macOS:    brew install exiftool\n"
    "  Linux:    sudo apt install libimage-exiftool-perl\n\n"
    "Install it, then reopen this app."
)


def exiftool_tags(path: Path) -> dict:
    proc = subprocess.run(
        ["exiftool", "-a", "-G1", "-j", "-n", str(path)],
        capture_output=True, text=True, check=True,
    )
    data = json.loads(proc.stdout)
    raw = data[0] if data else {}
    return {k: v for k, v in raw.items() if k.split(":")[-1] not in IGNORE_TAGS}


def compare_report(camera: Path, export: Path) -> str:
    a = exiftool_tags(camera)
    b = exiftool_tags(export)

    only_a = sorted(set(a) - set(b))
    only_b = sorted(set(b) - set(a))
    changed = sorted(k for k in set(a) & set(b) if str(a[k]) != str(b[k]))

    out = [
        f"Camera JPEG : {camera.name}   ({len(a)} tags)",
        f"LR export   : {export.name}   ({len(b)} tags)",
        "",
        "KEY TAGS — the ones you would ever search or sort by",
        "-" * 78,
        f"  {'tag':<20} {'camera JPEG':<26} {'LR export':<26}",
    ]
    for tag in KEY_TAGS:
        av = next((v for k, v in a.items() if k.split(":")[-1] == tag), "—")
        bv = next((v for k, v in b.items() if k.split(":")[-1] == tag), "—")
        flag = "  <-- MISSING" if bv == "—" and av != "—" else ""
        out.append(f"  {tag:<20} {str(av)[:25]:<26} {str(bv)[:25]:<26}{flag}")

    out += ["", f"LOST IN EXPORT — {len(only_a)} tags in the camera JPEG only",
            "-" * 78]
    out += [f"  {t:<46} {str(a[t])[:28]}" for t in only_a] or ["  (none)"]

    out += ["", f"ADDED BY EXPORT — {len(only_b)} tags", "-" * 78]
    out += [f"  {t:<46} {str(b[t])[:28]}" for t in only_b] or ["  (none)"]

    out += ["", f"CHANGED — {len(changed)} tags", "-" * 78]
    for tag in changed:
        out.append(f"  {tag}")
        out.append(f"      camera: {str(a[tag])[:60]}")
        out.append(f"      export: {str(b[tag])[:60]}")
    if not changed:
        out.append("  (none)")

    return "\n".join(out)


# ==========================================================================
# Application shell
# ==========================================================================
#
# Design notes, so later changes keep their reasoning:
#
#   The audience is photographers, who spend their day in Lightroom, Photo
#   Mechanic and Capture One. Those tools are dark, neutral and quiet so that
#   images read true, and they put numbers before words. This sits beside
#   them on the same machine, so it borrows that idiom rather than looking
#   like a web page.
#
#   The job is not really "delete files" — it is "trust me with your only
#   copy". So safety is shown rather than claimed: the proportion bar puts
#   the protected files on screen at the same weight as the removable ones,
#   and every destructive action states its count, its size and where things
#   are going before it will run.
#
#   One accent colour, racing green, and it is reserved for the thing you can
#   act on. Live numbers are set in a monospaced face so they stop jittering
#   as they count up.
#
# ==========================================================================

APP_NAME = "DoubleTake"
APP_VERSION = "2.0"
APP_BLURB = "Find the JPEGs your RAWs already cover"

# --------------------------------------------------------------------------
# Palette
# --------------------------------------------------------------------------
# Neutral greys with the faintest green cast, so the one chromatic thing on
# screen is the accent. Dark is the default because that is what photo tools
# do, but both are first-class.

PALETTES = {
    "dark": {
        "bg":        "#1A1C1B",
        "panel":     "#232624",
        "raised":    "#2B2F2C",
        "line":      "#383C39",
        "text":      "#E8EAE8",
        "dim":       "#949A95",
        "faint":     "#6B716C",
        "accent":    "#3E9A6B",
        "accent_hi": "#4FB07C",
        "on_accent": "#0A1F15",
        "sel":       "#2F3C35",
        "todo_bg":   "#3A2F1A", "todo_fg":    "#E3B569",
        "pend_bg":   "#1C2B3D", "pend_fg":    "#86B4E8",
        "done_bg":   "#1B3326", "done_fg":    "#6FC894",
        "none_bg":   "#262927", "none_fg":    "#8A908B",
        "warn":      "#D9A441",
    },
    "light": {
        "bg":        "#FFFFFF",
        "panel":     "#F5F7F5",
        "raised":    "#FFFFFF",
        "line":      "#DFE3E0",
        "text":      "#151816",
        "dim":       "#5F655F",
        "faint":     "#8A908B",
        "accent":    "#0B5537",
        "accent_hi": "#0E6B46",
        "on_accent": "#FFFFFF",
        "sel":       "#E4EFE8",
        "todo_bg":   "#FBF1DE", "todo_fg":    "#8A5A00",
        "pend_bg":   "#E7EFFA", "pend_fg":    "#1B4F8A",
        "done_bg":   "#E6F3EA", "done_fg":    "#1C6B36",
        "none_bg":   "#F0F1F0", "none_fg":    "#6E736F",
        "warn":      "#8A5A00",
    },
}

def detect_appearance() -> str:
    """The OS setting, if we can read it cheaply. Falls back to dark."""
    try:
        if sys.platform == "darwin":
            out = subprocess.run(
                ["defaults", "read", "-g", "AppleInterfaceStyle"],
                capture_output=True, text=True, timeout=2)
            return "dark" if "Dark" in out.stdout else "light"
        if sys.platform == "win32":
            import winreg
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
            value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return "light" if value else "dark"
    except Exception:  # noqa: BLE001 — appearance is cosmetic, never fatal
        pass
    return "dark"


def pick_font(candidates, fallback):
    """First installed family from `candidates`."""
    try:
        available = set(tkfont.families())
    except tk.TclError:
        return fallback
    for name in candidates:
        if name in available:
            return name
    return fallback


class Theme:
    """Colours, fonts and the spacing scale, in one place."""

    # 4-point spacing scale.
    XS, SM, MD, LG, XL = 4, 8, 14, 20, 28

    def __init__(self, mode: str):
        self.mode = mode
        self.c = PALETTES[mode]

        if sys.platform == "darwin":
            ui = pick_font(["SF Pro Text", "Helvetica Neue"], "Helvetica")
            mono = pick_font(["SF Mono", "Menlo"], "Courier")
            base = 13
        elif sys.platform == "win32":
            ui = pick_font(["Segoe UI Variable Text", "Segoe UI"], "Tahoma")
            mono = pick_font(["Cascadia Mono", "Consolas"], "Courier New")
            base = 10
        else:
            ui = pick_font(["Inter", "Cantarell", "DejaVu Sans"], "TkDefaultFont")
            mono = pick_font(["JetBrains Mono", "Fira Mono", "DejaVu Sans Mono"],
                             "Courier")
            base = 10

        self.ui_family, self.mono_family = ui, mono
        f = lambda size, weight="normal", fam=ui: tkfont.Font(  # noqa: E731
            family=fam, size=size, weight=weight)

        # A modular scale, roughly 1.25, rounded to whole points.
        self.f_readout = f(base + 17, "bold")
        self.f_title   = f(base + 5, "bold")
        self.f_heading = f(base + 2, "bold")
        self.f_body    = f(base)
        self.f_bold    = f(base, "bold")
        self.f_small   = f(base - 1)
        self.f_micro   = f(base - 2)
        self.f_num     = f(base, fam=mono)
        self.f_num_big = f(base + 3, "bold", mono)

    def status_colours(self, status: str):
        c = self.c
        return {
            STATUS_TODO:    (c["todo_bg"], c["todo_fg"]),
            STATUS_PENDING: (c["pend_bg"], c["pend_fg"]),
            STATUS_DONE:    (c["done_bg"], c["done_fg"]),
            STATUS_EMPTY:   (c["none_bg"], c["none_fg"]),
        }.get(status, (c["panel"], c["text"]))


def apply_theme(root: "tk.Tk", theme: Theme) -> None:
    """Restyle every ttk widget class we use."""
    c = theme.c
    style = ttk.Style(root)
    # clam is the only built-in theme that honours colour settings on all
    # three platforms. aqua silently ignores most of them.
    style.theme_use("clam")

    root.configure(background=c["bg"])

    style.configure(".", background=c["bg"], foreground=c["text"],
                    fieldbackground=c["raised"], bordercolor=c["line"],
                    focuscolor=c["accent"], font=theme.f_body)

    style.configure("TFrame", background=c["bg"])
    style.configure("Panel.TFrame", background=c["panel"])
    style.configure("Rail.TFrame", background=c["panel"])

    style.configure("TLabel", background=c["bg"], foreground=c["text"],
                    font=theme.f_body)
    style.configure("Dim.TLabel", foreground=c["dim"])
    style.configure("Faint.TLabel", foreground=c["faint"], font=theme.f_small)
    style.configure("Heading.TLabel", font=theme.f_heading)
    style.configure("Title.TLabel", font=theme.f_title)
    style.configure("Num.TLabel", font=theme.f_num, foreground=c["text"])
    style.configure("Panel.TLabel", background=c["panel"])
    style.configure("PanelDim.TLabel", background=c["panel"],
                    foreground=c["dim"])

    # Buttons -------------------------------------------------------------
    # Uses the panel tone, not the raised one: in light mode "raised" is the
    # same white as the page, which left secondary buttons invisible.
    style.configure("TButton", background=c["panel"], foreground=c["text"],
                    bordercolor=c["line"], lightcolor=c["panel"],
                    darkcolor=c["panel"], relief="solid", borderwidth=1,
                    padding=(14, 7), font=theme.f_body)
    style.map("TButton",
              background=[("pressed", c["line"]), ("active", c["raised"]),
                          ("disabled", c["bg"])],
              bordercolor=[("disabled", c["line"])],
              foreground=[("disabled", c["faint"])])

    style.configure("Primary.TButton", background=c["accent"],
                    foreground=c["on_accent"], bordercolor=c["accent"],
                    lightcolor=c["accent"], darkcolor=c["accent"],
                    relief="solid", borderwidth=1,
                    font=theme.f_bold, padding=(16, 8))
    style.map("Primary.TButton",
              background=[("pressed", c["accent"]), ("active", c["accent_hi"]),
                          ("disabled", c["panel"])],
              foreground=[("disabled", c["faint"])],
              bordercolor=[("disabled", c["line"])])

    style.configure("Quiet.TButton", background=c["panel"],
                    foreground=c["dim"], bordercolor=c["panel"],
                    lightcolor=c["panel"], darkcolor=c["panel"],
                    padding=(10, 6))
    style.map("Quiet.TButton",
              background=[("active", c["raised"])],
              foreground=[("active", c["text"]), ("disabled", c["faint"])])

    # Inputs --------------------------------------------------------------
    style.configure("TEntry", fieldbackground=c["raised"],
                    foreground=c["text"], bordercolor=c["line"],
                    lightcolor=c["line"], darkcolor=c["line"],
                    insertcolor=c["text"], padding=7)
    style.map("TEntry", bordercolor=[("focus", c["accent"])])

    style.configure("TCombobox", fieldbackground=c["raised"],
                    background=c["raised"], foreground=c["text"],
                    bordercolor=c["line"], lightcolor=c["line"],
                    darkcolor=c["line"], arrowcolor=c["dim"],
                    selectbackground=c["raised"], selectforeground=c["text"],
                    padding=6, relief="flat")
    style.map("TCombobox",
              fieldbackground=[("readonly", c["raised"])],
              bordercolor=[("focus", c["accent"])])
    root.option_add("*TCombobox*Listbox.background", c["raised"])
    root.option_add("*TCombobox*Listbox.foreground", c["text"])
    root.option_add("*TCombobox*Listbox.selectBackground", c["accent"])
    root.option_add("*TCombobox*Listbox.selectForeground", c["on_accent"])

    style.configure("TCheckbutton", background=c["bg"], foreground=c["text"],
                    indicatorcolor=c["raised"], focuscolor=c["bg"])
    style.map("TCheckbutton",
              indicatorcolor=[("selected", c["accent"])],
              background=[("active", c["bg"])])

    # Progress ------------------------------------------------------------
    style.configure("Thin.Horizontal.TProgressbar",
                    troughcolor=c["panel"], background=c["accent"],
                    bordercolor=c["panel"], lightcolor=c["accent"],
                    darkcolor=c["accent"], thickness=5)

    # Tables --------------------------------------------------------------
    style.configure("Treeview", background=c["raised"],
                    fieldbackground=c["raised"], foreground=c["text"],
                    bordercolor=c["line"], rowheight=28, font=theme.f_body)
    style.map("Treeview",
              background=[("selected", c["sel"])],
              foreground=[("selected", c["text"])])
    style.configure("Treeview.Heading", background=c["panel"],
                    foreground=c["dim"], relief="flat", font=theme.f_small,
                    padding=(8, 7))
    style.map("Treeview.Heading", background=[("active", c["panel"])])

    style.configure("Vertical.TScrollbar", background=c["panel"],
                    troughcolor=c["bg"], bordercolor=c["bg"],
                    arrowcolor=c["dim"], relief="flat")
    style.configure("Horizontal.TScrollbar", background=c["panel"],
                    troughcolor=c["bg"], bordercolor=c["bg"],
                    arrowcolor=c["dim"], relief="flat")


# --------------------------------------------------------------------------
# Settings, remembered between runs
# --------------------------------------------------------------------------

def settings_path() -> Path:
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / APP_NAME
    elif sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", Path.home())) / APP_NAME
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME",
                                   Path.home() / ".config")) / APP_NAME
    return base / "settings.json"


def load_settings() -> dict:
    try:
        return json.loads(settings_path().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — a missing or broken file is fine
        return {}


def save_settings(data: dict) -> None:
    try:
        p = settings_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError:
        pass


def reveal(path: Path) -> None:
    """Show a file or folder in Finder / Explorer / the desktop file manager."""
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(path)])
        elif sys.platform == "win32":
            subprocess.Popen(["explorer", "/select,", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path.parent)])
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------
# Small custom widgets
# --------------------------------------------------------------------------

class ProportionBar(tk.Canvas):
    """
    One bar showing what a scan is made of, by size.

    This is the safety story in a single glance: the removable slice sits
    next to the protected slices at the same weight, so you can see what is
    being left alone rather than taking it on faith.
    """

    def __init__(self, master, theme: Theme, height=10, **kw):
        super().__init__(master, height=height, highlightthickness=0,
                         bd=0, background=theme.c["panel"], **kw)
        self.theme = theme
        self.segments: list[tuple[int, str]] = []
        self.bind("<Configure>", lambda _e: self._draw())

    def set_segments(self, segments):
        """segments: [(value, colour), …]"""
        self.segments = [(v, c) for v, c in segments if v > 0]
        self._draw()

    def _draw(self):
        self.delete("all")
        w = self.winfo_width()
        h = int(self["height"])
        if w <= 1:
            return
        c = self.theme.c
        if not self.segments:
            self.create_rectangle(0, 0, w, h, fill=c["line"], outline="")
            return

        total = sum(v for v, _ in self.segments)
        # Every non-zero slice stays visible even when it is a rounding error
        # next to the others — a single protected file still matters.
        min_px = 3
        widths, x = [], 0
        for value, colour in self.segments:
            px = max(min_px, int(w * value / total))
            widths.append((px, colour))
        overflow = sum(p for p, _ in widths) - w
        if overflow > 0:
            biggest = max(range(len(widths)), key=lambda i: widths[i][0])
            px, col = widths[biggest]
            widths[biggest] = (max(min_px, px - overflow), col)
        for px, colour in widths:
            self.create_rectangle(x, 0, x + px, h, fill=colour, outline="")
            x += px


class Readout(ttk.Frame):
    """A number with a label under it. Figures are monospaced so they sit
    still while a scan updates them."""

    def __init__(self, master, theme: Theme, label: str, swatch=None,
                 big=False):
        super().__init__(master, style="Panel.TFrame")
        self.theme = theme
        row = tk.Frame(self, background=theme.c["panel"])
        row.pack(anchor="w")
        if swatch:
            self.dot = tk.Frame(row, background=swatch, width=8, height=8)
            self.dot.pack(side="left", padx=(0, 6), pady=(0, 2))
        self.value = ttk.Label(
            row, text="\u2014",
            font=theme.f_num_big if not big else theme.f_readout,
            style="Panel.TLabel")
        self.value.pack(side="left")
        self.caption = ttk.Label(self, text=label, style="PanelDim.TLabel",
                                 font=theme.f_small)
        self.caption.pack(anchor="w", pady=(1, 0))

    def set(self, value: str, caption: str | None = None):
        self.value.configure(text=value)
        if caption is not None:
            self.caption.configure(text=caption)


def panel(master, theme: Theme, pad=None) -> tk.Frame:
    """A flat surface. No shadow, no radius — the border does the work."""
    p = tk.Frame(master, background=theme.c["panel"],
                 highlightbackground=theme.c["line"],
                 highlightcolor=theme.c["line"], highlightthickness=1, bd=0)
    return p


def field_row(master, theme: Theme, label: str, var, on_browse,
              browse_text="Choose…"):
    """Label, path box and a browse button on one line."""
    row = ttk.Frame(master)
    ttk.Label(row, text=label, style="Dim.TLabel",
              width=10).pack(side="left")
    entry = ttk.Entry(row, textvariable=var)
    entry.pack(side="left", fill="x", expand=True, padx=(0, Theme.SM))
    ttk.Button(row, text=browse_text, command=on_browse).pack(side="left")
    return row

# --------------------------------------------------------------------------
# Survey — which folders still hold duplicates
# --------------------------------------------------------------------------

class SurveyView(ttk.Frame):
    """The starting point: look over a whole drive before touching anything."""

    title = "Survey"
    blurb = "Check a drive and see which folders still hold duplicates."

    def __init__(self, master, app):
        super().__init__(master)
        self.app, self.theme = app, app.theme
        t, c = self.theme, self.theme.c
        s = app.settings

        head = ttk.Frame(self)
        head.pack(fill="x", pady=(0, t.MD))
        ttk.Label(head, text="Survey", style="Title.TLabel").pack(anchor="w")
        ttk.Label(head, text=self.blurb, style="Dim.TLabel").pack(
            anchor="w", pady=(2, 0))

        # --- inputs -------------------------------------------------------
        box = panel(self, t)
        box.pack(fill="x")
        inner = tk.Frame(box, background=c["panel"])
        inner.pack(fill="x", padx=t.MD, pady=t.MD)

        self.folder_var = tk.StringVar(value=s.get("survey_folder", ""))
        row = ttk.Frame(inner, style="Panel.TFrame")
        row.pack(fill="x")
        ttk.Label(row, text="Location", style="PanelDim.TLabel",
                  width=10).pack(side="left")
        ttk.Entry(row, textvariable=self.folder_var).pack(
            side="left", fill="x", expand=True, padx=(0, t.SM))
        ttk.Button(row, text="Choose…", command=self._pick).pack(side="left")

        row2 = ttk.Frame(inner, style="Panel.TFrame")
        row2.pack(fill="x", pady=(t.SM, 0))
        ttk.Label(row2, text="Grouping", style="PanelDim.TLabel",
                  width=10).pack(side="left")
        self.depth_var = tk.IntVar(value=int(s.get("survey_depth", 1)))
        ttk.Combobox(row2, textvariable=self.depth_var, state="readonly",
                     width=3, values=[1, 2, 3]).pack(side="left")
        ttk.Label(row2, style="PanelDim.TLabel", font=t.f_small,
                  text="  Folders this many levels down become one row each. "
                       "Use 2 when the location holds year folders."
                  ).pack(side="left")

        # --- run ----------------------------------------------------------
        run = ttk.Frame(self)
        run.pack(fill="x", pady=(t.MD, 0))
        self.go_btn = ttk.Button(run, text="Start survey", style="Primary.TButton",
                                 command=self._start)
        self.go_btn.pack(side="left")
        self.stop_btn = ttk.Button(run, text="Stop", style="Quiet.TButton",
                                   state="disabled", command=app.cancel)
        self.stop_btn.pack(side="left", padx=(t.SM, 0))

        prog = ttk.Frame(run)
        self.prog = prog
        self.bar = ttk.Progressbar(prog, style="Thin.Horizontal.TProgressbar",
                                   mode="determinate")
        self.bar.pack(fill="x")
        line = ttk.Frame(prog)
        line.pack(fill="x", pady=(5, 0))
        self.count_lbl = ttk.Label(line, text="", style="Faint.TLabel",
                                   font=t.f_num)
        self.count_lbl.pack(side="left")
        self.eta_lbl = ttk.Label(line, text="", style="Faint.TLabel")
        self.eta_lbl.pack(side="right")

        self.status_lbl = ttk.Label(self, text="", style="Dim.TLabel")
        self.status_lbl.pack(anchor="w", pady=(t.SM, 0))

        # --- totals ---------------------------------------------------------
        self.totals_box = panel(self, t)
        self.totals_box.pack(fill="x", pady=(t.MD, 0))
        ti = tk.Frame(self.totals_box, background=c["panel"])
        ti.pack(fill="x", padx=t.MD, pady=t.MD)

        left = tk.Frame(ti, background=c["panel"])
        left.pack(side="left")
        self.reclaim = Readout(left, t, "still to reclaim", big=True)
        self.reclaim.set("Not yet")
        self.reclaim.pack(anchor="w")

        right = tk.Frame(ti, background=c["panel"])
        right.pack(side="right")
        self.r_todo = Readout(right, t, "to do", swatch=c["todo_fg"])
        self.r_pend = Readout(right, t, "awaiting checks", swatch=c["pend_fg"])
        self.r_done = Readout(right, t, "done", swatch=c["done_fg"])
        for w in (self.r_todo, self.r_pend, self.r_done):
            w.pack(side="left", padx=(t.LG, 0))

        # --- table ----------------------------------------------------------
        tablewrap = panel(self, t)
        tablewrap.pack(fill="both", expand=True, pady=(t.MD, 0))
        self.tablewrap = tablewrap

        cols = ("folder", "status", "reclaim", "jpegs", "raws", "modified")
        heads = [("folder", "Folder", 300, "w"), ("status", "Status", 150, "w"),
                 ("reclaim", "To reclaim", 110, "e"),
                 ("jpegs", "Camera JPEGs", 110, "e"),
                 ("raws", "RAWs", 80, "e"),
                 ("modified", "Last shot", 100, "w")]
        self.tree = ttk.Treeview(tablewrap, columns=cols, show="headings",
                                 height=6)
        for key, head, width, anchor in heads:
            self.tree.heading(key, text=head)
            self.tree.column(key, width=width, anchor=anchor)
        vsb = ttk.Scrollbar(tablewrap, orient="vertical",
                            command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.vsb = vsb
        self.tree.bind("<Double-1>", self._open_in_clean)

        for key, status in (("todo", STATUS_TODO), ("pend", STATUS_PENDING),
                            ("done", STATUS_DONE), ("none", STATUS_EMPTY)):
            _bg, fg = t.status_colours(status)
            self.tree.tag_configure(key, foreground=fg)

        self.empty = ttk.Label(
            tablewrap, style="PanelDim.TLabel", justify="center",
            text="No survey yet.\nChoose a location above and start a survey "
                 "to see which folders still hold duplicates.")

        # --- footer ---------------------------------------------------------
        foot = ttk.Frame(self)
        foot.pack(side="bottom", fill="x", pady=(t.MD, 0))
        self.tablewrap.pack_forget()
        self.tablewrap.pack(fill="both", expand=True, pady=(t.MD, 0))
        self.save_btn = ttk.Button(foot, text="Save as spreadsheet…",
                                   state="disabled", command=self._save)
        self.save_btn.pack(side="left")
        self.hint = ttk.Label(foot, style="Faint.TLabel",
                              text="Double-click any folder to clean it.")
        self.hint.pack(side="left", padx=(t.MD, 0))

        self.rows: list[dict] = []
        self.parent_path: Path | None = None
        self.rate: Rate | None = None
        self._show_empty(True)

    # -- helpers -----------------------------------------------------------

    def _show_empty(self, show: bool):
        if show:
            self.tree.pack_forget()
            self.vsb.pack_forget()
            self.empty.place(relx=0.5, rely=0.5, anchor="center")
        else:
            self.empty.place_forget()
            self.tree.pack(side="left", fill="both", expand=True)
            self.vsb.pack(side="right", fill="y")

    def _pick(self):
        start = self.folder_var.get() or str(Path.home())
        chosen = filedialog.askdirectory(
            title="Choose the folder that holds your shoots",
            initialdir=start if Path(start).is_dir() else str(Path.home()))
        if chosen:
            self.folder_var.set(chosen)

    def set_running(self, running: bool):
        self.go_btn.configure(state="disabled" if running else "normal")
        self.stop_btn.configure(state="normal" if running else "disabled")

    # -- run ---------------------------------------------------------------

    def _start(self):
        folder = self.folder_var.get().strip()
        if not folder or not Path(folder).is_dir():
            messagebox.showerror(
                "That folder is not there",
                "Choose a folder that exists, then start the survey again.")
            return
        if not self.app.claim():
            return

        self.rows = []
        self.parent_path = Path(folder)
        self.app.settings["survey_folder"] = folder
        self.app.settings["survey_depth"] = self.depth_var.get()

        self.tree.delete(*self.tree.get_children())
        self._show_empty(True)
        self.save_btn.configure(state="disabled")
        for r in (self.r_todo, self.r_pend, self.r_done):
            r.set("—")
        self.reclaim.set("Not yet")
        self.bar.configure(value=0, maximum=100)
        self.count_lbl.configure(text="")
        self.eta_lbl.configure(text="")
        self.status_lbl.configure(text="Looking for folders…")
        self.set_running(True)
        self.prog.pack(side="left", fill="x", expand=True,
                       padx=(self.theme.MD, 0))
        self.rate = None

        parent, depth = Path(folder), self.depth_var.get()
        q, stop = self.app.msgq, self.app.stop_event

        def worker():
            def progress(phase, done, total, label="", pos=None):
                q.put(("survey:progress", (phase, done, total, label, pos)))
            try:
                rows = build_inventory(parent, depth, progress, stop)
                q.put(("survey:done", rows))
            except Cancelled:
                q.put(("survey:stopped", None))
            except Exception as exc:  # noqa: BLE001
                q.put(("error", f"{type(exc).__name__}: {exc}"))

        threading.Thread(target=worker, daemon=True).start()

    def on_message(self, kind: str, payload):
        if kind == "survey:progress":
            self._on_progress(*payload)
        elif kind == "survey:done":
            self._finished(payload)
        elif kind == "survey:stopped":
            self.set_running(False)
            self.status_lbl.configure(text="Survey stopped.")
            self.app.release()

    def _on_progress(self, phase, done, total, label, pos=None):
        if phase == "counting":
            # `done` is a running file count here, and the bar tracks folders.
            self.bar.configure(maximum=max(total, 1), value=pos or 0)
            where = f" in {label}" if label else ""
            self.status_lbl.configure(
                text=f"Counting folder {pos or 0} of {total}{where}")
            self.count_lbl.configure(text=f"{done:,} JPEGs found so far")
            self.eta_lbl.configure(text="")
            return

        if phase == "reading":
            if self.rate is None:
                self.rate = Rate()
            self.rate.update(done)
            self.bar.configure(maximum=max(total, 1), value=done)
            self.status_lbl.configure(
                text=f"Reading {label}" if label else "Reading")
            _ = pos
            self.count_lbl.configure(text=f"{done:,} of {total:,} JPEGs")
            self.eta_lbl.configure(text=fmt_duration(self.rate.eta(done, total)))

    def _finished(self, rows):
        self.rows = rows
        self.app.release()
        self.set_running(False)
        self.eta_lbl.configure(text="")
        self.tree.delete(*self.tree.get_children())

        tag = {STATUS_TODO: "todo", STATUS_PENDING: "pend",
               STATUS_DONE: "done", STATUS_EMPTY: "none"}
        for r in rows:
            self.tree.insert(
                "", "end", values=(
                    r["folder"], STATUS_DOT + r["status"],
                    human(r["reclaim_bytes"]) if r["reclaim_bytes"] else "—",
                    f"{r['candidates']:,}", f"{r['raws']:,}", r["modified"]),
                tags=(tag.get(r["status"], ""),))

        n_todo = sum(1 for r in rows if r["status"] == STATUS_TODO)
        n_pend = sum(1 for r in rows if r["status"] == STATUS_PENDING)
        n_done = sum(1 for r in rows if r["status"] == STATUS_DONE)
        total = sum(r["reclaim_bytes"] for r in rows)

        self.r_todo.set(f"{n_todo:,}")
        self.r_pend.set(f"{n_pend:,}")
        self.r_done.set(f"{n_done:,}")
        self.reclaim.set(human(total) if total else "Nothing")

        self._show_empty(not rows)
        self.save_btn.configure(state="normal" if rows else "disabled")
        self.bar.configure(value=self.bar["maximum"])
        self.count_lbl.configure(text=f"{len(rows):,} folders")
        self.status_lbl.configure(
            text="Survey complete." if rows else
            "No folders found here. Try a different location, or change the "
            "grouping.")

    # -- actions -----------------------------------------------------------

    def _open_in_clean(self, _event=None):
        sel = self.tree.selection()
        if not sel or not self.rows:
            return
        index = self.tree.index(sel[0])
        row = self.rows[index]
        self.app.show("clean")
        self.app.views["clean"].load_folder(row["path"])

    def _save(self):
        if not self.rows:
            return
        stamp = datetime.now().strftime("%Y-%m-%d")
        chosen = filedialog.asksaveasfilename(
            title="Save the survey", defaultextension=".xlsx",
            initialfile=f"Photo folders {stamp}.xlsx",
            filetypes=[("Excel workbook", "*.xlsx"), ("CSV file", "*.csv")])
        if not chosen:
            return
        try:
            written, kind = save_inventory(Path(chosen), self.rows,
                                           self.parent_path or Path("."))
        except OSError as exc:
            messagebox.showerror("The file could not be written", str(exc))
            return

        if kind == "csv" and Path(chosen).suffix.lower() == ".xlsx":
            messagebox.showinfo(
                "Saved as CSV",
                f"Excel formatting needs the openpyxl package, which is not "
                f"installed, so this was saved as a CSV:\n\n{written}\n\n"
                f"CSV opens in Excel, Numbers and Google Sheets. To get the "
                f"formatted workbook, install openpyxl and save again:\n\n"
                f"    pip3 install openpyxl")
        self.status_lbl.configure(text=f"Saved to {written.name}")
        reveal(written)


# --------------------------------------------------------------------------
# Clean — one folder at a time
# --------------------------------------------------------------------------

class CleanView(ttk.Frame):

    title = "Clean"
    blurb = "Move the duplicate JPEGs out of one folder."

    def __init__(self, master, app):
        super().__init__(master)
        self.app, self.theme = app, app.theme
        t, c = self.theme, self.theme.c
        s = app.settings

        head = ttk.Frame(self)
        head.pack(fill="x", pady=(0, t.MD))
        ttk.Label(head, text="Clean", style="Title.TLabel").pack(anchor="w")
        ttk.Label(head, text=self.blurb, style="Dim.TLabel").pack(
            anchor="w", pady=(2, 0))

        box = panel(self, t)
        box.pack(fill="x")
        inner = tk.Frame(box, background=c["panel"])
        inner.pack(fill="x", padx=t.MD, pady=t.MD)

        self.folder_var = tk.StringVar(value=s.get("clean_folder", ""))
        row = ttk.Frame(inner, style="Panel.TFrame")
        row.pack(fill="x")
        ttk.Label(row, text="Folder", style="PanelDim.TLabel",
                  width=10).pack(side="left")
        ttk.Entry(row, textvariable=self.folder_var).pack(
            side="left", fill="x", expand=True, padx=(0, t.SM))
        ttk.Button(row, text="Choose…", command=self._pick).pack(side="left")

        row2 = ttk.Frame(inner, style="Panel.TFrame")
        row2.pack(fill="x", pady=(t.SM, 0))
        ttk.Label(row2, text="", style="PanelDim.TLabel", width=10).pack(side="left")
        self.recursive_var = tk.BooleanVar(value=s.get("clean_recursive", True))
        cb = tk.Checkbutton(
            row2, text="Look inside subfolders", variable=self.recursive_var,
            background=c["panel"], foreground=c["text"],
            activebackground=c["panel"], activeforeground=c["text"],
            selectcolor=c["raised"], highlightthickness=0, bd=0,
            font=t.f_body)
        cb.pack(side="left")

        run = ttk.Frame(self)
        run.pack(fill="x", pady=(t.MD, 0))
        self.go_btn = ttk.Button(run, text="Scan folder",
                                 style="Primary.TButton", command=self._start)
        self.go_btn.pack(side="left")
        self.stop_btn = ttk.Button(run, text="Stop", style="Quiet.TButton",
                                   state="disabled", command=app.cancel)
        self.stop_btn.pack(side="left", padx=(t.SM, 0))

        prog = ttk.Frame(run)
        self.prog = prog
        self.bar = ttk.Progressbar(prog, style="Thin.Horizontal.TProgressbar",
                                   mode="determinate")
        self.bar.pack(fill="x")
        line = ttk.Frame(prog)
        line.pack(fill="x", pady=(5, 0))
        self.count_lbl = ttk.Label(line, text="", style="Faint.TLabel",
                                   font=t.f_num)
        self.count_lbl.pack(side="left")
        self.eta_lbl = ttk.Label(line, text="", style="Faint.TLabel")
        self.eta_lbl.pack(side="right")

        self.status_lbl = ttk.Label(self, text="", style="Dim.TLabel")
        self.status_lbl.pack(anchor="w", pady=(t.SM, 0))

        # --- what the scan found -------------------------------------------
        res = panel(self, t)
        res.pack(fill="x", pady=(t.MD, 0))
        ri = tk.Frame(res, background=c["panel"])
        ri.pack(fill="x", padx=t.MD, pady=t.MD)

        topline = tk.Frame(ri, background=c["panel"])
        topline.pack(fill="x")
        self.free = Readout(topline, t, "can be moved out", big=True)
        self.free.set("Not yet")
        self.free.pack(side="left")

        stats = tk.Frame(topline, background=c["panel"])
        stats.pack(side="right")
        self.s_cand = Readout(stats, t, "duplicates", swatch=c["accent"])
        self.s_orph = Readout(stats, t, "only copy", swatch=c["warn"])
        self.s_adobe = Readout(stats, t, "your exports", swatch=c["pend_fg"])
        self.s_raw = Readout(stats, t, "lone RAWs", swatch=c["faint"])
        for w in (self.s_cand, self.s_orph, self.s_adobe, self.s_raw):
            w.pack(side="left", padx=(t.LG, 0))

        self.propbar = ProportionBar(ri, t, height=10)
        self.propbar.pack(fill="x", pady=(t.MD, 0))
        self.proplegend = ttk.Label(
            ri, style="PanelDim.TLabel", font=t.f_small,
            text="Only the green part is ever moved. Everything else stays "
                 "exactly where it is.")
        self.proplegend.pack(anchor="w", pady=(6, 0))

        # --- file list -------------------------------------------------------
        listwrap = panel(self, t)
        listwrap.pack(fill="both", expand=True, pady=(t.MD, 0))
        self.listwrap = listwrap

        bar = tk.Frame(listwrap, background=c["panel"])
        bar.pack(fill="x", padx=t.MD, pady=(t.SM, t.SM))
        ttk.Label(bar, text="Showing", style="PanelDim.TLabel").pack(side="left")
        self.filter_var = tk.StringVar(value="Duplicates")
        combo = ttk.Combobox(bar, textvariable=self.filter_var, width=20,
                             state="readonly",
                             values=["Duplicates", "Only copy", "Your exports",
                                     "Lone RAWs"])
        combo.pack(side="left", padx=t.SM)
        combo.bind("<<ComboboxSelected>>", lambda _e: self._fill())
        self.shown_lbl = ttk.Label(bar, text="", style="PanelDim.TLabel",
                                   font=t.f_small)
        self.shown_lbl.pack(side="left")

        cols = ("file", "size", "raw")
        self.tree = ttk.Treeview(listwrap, columns=cols, show="headings",
                                 height=6)
        for key, head, width, anchor in (("file", "File", 420, "w"),
                                         ("size", "Size", 90, "e"),
                                         ("raw", "Paired RAW", 300, "w")):
            self.tree.heading(key, text=head)
            self.tree.column(key, width=width, anchor=anchor)
        vsb = ttk.Scrollbar(listwrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.vsb = vsb

        self.empty = ttk.Label(
            listwrap, style="PanelDim.TLabel", justify="center",
            text="No scan yet.\nChoose a folder above and scan it. Nothing is "
                 "moved until you ask for it.")

        foot = ttk.Frame(self)
        foot.pack(side="bottom", fill="x", pady=(t.MD, 0))
        self.listwrap.pack_forget()
        self.listwrap.pack(fill="both", expand=True, pady=(t.MD, 0))
        self.csv_btn = ttk.Button(foot, text="Save the full list…",
                                  state="disabled", command=self._save_csv)
        self.csv_btn.pack(side="left")
        self.move_btn = ttk.Button(foot, text="Move duplicates aside",
                                   style="Primary.TButton", state="disabled",
                                   command=self._move)
        self.move_btn.pack(side="left", padx=(t.SM, 0))
        ttk.Label(foot, style="Faint.TLabel",
                  text="Files are moved, never deleted. You delete them once "
                       "you have checked.").pack(side="left", padx=(t.MD, 0))

        self.result: dict | None = None
        self.rate: Rate | None = None
        self._show_empty(True)

    # -- helpers -----------------------------------------------------------

    def _show_empty(self, show: bool):
        if show:
            self.tree.pack_forget()
            self.vsb.pack_forget()
            self.empty.place(relx=0.5, rely=0.55, anchor="center")
        else:
            self.empty.place_forget()
            self.tree.pack(side="left", fill="both", expand=True)
            self.vsb.pack(side="right", fill="y")

    def _pick(self):
        start = self.folder_var.get() or str(Path.home())
        chosen = filedialog.askdirectory(
            title="Choose a folder to scan",
            initialdir=start if Path(start).is_dir() else str(Path.home()))
        if chosen:
            self.folder_var.set(chosen)

    def load_folder(self, path: str):
        """Called when a row is double-clicked over on the Survey screen."""
        self.folder_var.set(path)
        self.status_lbl.configure(text="Ready to scan this folder.")

    def set_running(self, running: bool):
        self.go_btn.configure(state="disabled" if running else "normal")
        self.stop_btn.configure(state="normal" if running else "disabled")

    # -- scan ---------------------------------------------------------------

    def _start(self):
        folder = self.folder_var.get().strip()
        if not folder or not Path(folder).is_dir():
            messagebox.showerror(
                "That folder is not there",
                "Choose a folder that exists, then scan again.")
            return
        if not self.app.claim():
            return

        self.app.settings["clean_folder"] = folder
        self.app.settings["clean_recursive"] = self.recursive_var.get()

        self.result = None
        self.rate = None
        self.tree.delete(*self.tree.get_children())
        self._show_empty(True)
        self.csv_btn.configure(state="disabled")
        self.move_btn.configure(state="disabled", text="Move duplicates aside")
        for r in (self.s_cand, self.s_orph, self.s_adobe, self.s_raw):
            r.set("—")
        self.free.set("Not yet")
        self.propbar.set_segments([])
        self.bar.configure(value=0, maximum=100)
        self.count_lbl.configure(text="")
        self.eta_lbl.configure(text="")
        self.status_lbl.configure(text="Starting…")
        self.set_running(True)
        self.prog.pack(side="left", fill="x", expand=True,
                       padx=(self.theme.MD, 0))

        path, recursive = Path(folder), self.recursive_var.get()
        q, stop = self.app.msgq, self.app.stop_event

        def worker():
            def progress(phase, done, total):
                q.put(("clean:progress", (phase, done, total)))
            try:
                res = scan_tree(path, progress, stop, recursive)
                q.put(("clean:done", res))
            except Cancelled:
                q.put(("clean:stopped", None))
            except Exception as exc:  # noqa: BLE001
                q.put(("error", f"{type(exc).__name__}: {exc}"))

        threading.Thread(target=worker, daemon=True).start()

    def on_message(self, kind, payload):
        if kind == "clean:progress":
            self._on_progress(*payload)
        elif kind == "clean:done":
            self._scan_finished(payload)
        elif kind == "clean:stopped":
            self.set_running(False)
            self.status_lbl.configure(text="Scan stopped.")
            self.app.release()
        elif kind == "clean:moved":
            self._move_finished(payload)

    def _on_progress(self, phase, done, total):
        if total:
            if self.rate is None:
                self.rate = Rate()
            self.rate.update(done)
            self.bar.configure(maximum=total, value=done)
            self.count_lbl.configure(text=f"{done:,} of {total:,}")
            self.eta_lbl.configure(text=fmt_duration(self.rate.eta(done, total)))
        else:
            self.bar.configure(maximum=100, value=0)
            self.count_lbl.configure(text=f"{done:,} files")
            self.eta_lbl.configure(text="")
        self.status_lbl.configure(
            text={"Indexing": "Looking through the folder…",
                  "Reading JPEGs": "Reading JPEGs…",
                  "Moving files": "Moving files…"}.get(phase, phase))

    def _scan_finished(self, result):
        self.result = result
        self.app.release()
        self.set_running(False)
        self.rate = None
        self.eta_lbl.configure(text="")

        t = totals(result)
        c = self.theme.c
        self.s_cand.set(f"{t['candidates'][0]:,}")
        self.s_orph.set(f"{t['orphans'][0]:,}")
        self.s_adobe.set(f"{t['adobe'][0]:,}")
        self.s_raw.set(f"{t['raw_only'][0]:,}")
        self.free.set(human(t["candidates"][1]) if t["candidates"][1]
                      else "Nothing")

        raw_bytes = sum(safe_size(p) for p in result["raw_only"])
        self.propbar.set_segments([
            (t["candidates"][1], c["accent"]),
            (t["orphans"][1], c["warn"]),
            (t["adobe"][1], c["pend_fg"]),
            (raw_bytes, c["faint"]),
        ])

        self._fill()
        self.csv_btn.configure(state="normal")
        n = t["candidates"][0]
        self.move_btn.configure(
            state="normal" if n else "disabled",
            text=f"Move {n:,} files aside" if n else "Move duplicates aside")

        scope = ("including subfolders" if result.get("recursive", True)
                 else "this folder only")
        self.status_lbl.configure(
            text=f"Scan complete, {scope}."
            if n else f"Scan complete, {scope}. Nothing to move here.")
        self.bar.configure(value=self.bar["maximum"])

        if result["orphans"]:
            messagebox.showwarning(
                "Some JPEGs have no RAW",
                f"{len(result['orphans']):,} JPEGs have no RAW of the same "
                f"name in their folder, so for those frames the JPEG is the "
                f"only copy.\n\nThey are left alone. To look at them, switch "
                f"the Showing list to “Only copy”.")

    def _fill(self):
        self.tree.delete(*self.tree.get_children())
        if not self.result:
            self._show_empty(True)
            return
        root = self.result.get("root")

        def rel(p):
            try:
                return str(Path(p).relative_to(root))
            except (ValueError, TypeError):
                return str(p)

        choice = self.filter_var.get()
        if choice == "Duplicates":
            rows = [(rel(j), human(s), rel(r))
                    for j, s, r in self.result["candidates"]]
        elif choice == "Only copy":
            rows = [(rel(j), human(s), "none")
                    for j, s in self.result["orphans"]]
        elif choice == "Your exports":
            rows = [(rel(j), human(s), "") for j, s in self.result["adobe"]]
        else:
            rows = [(rel(r), human(safe_size(r)), "")
                    for r in self.result["raw_only"]]

        self._show_empty(not rows)
        for row in rows[:MAX_ROWS_SHOWN]:
            self.tree.insert("", "end", values=row)
        if len(rows) > MAX_ROWS_SHOWN:
            self.shown_lbl.configure(
                text=f"  first {MAX_ROWS_SHOWN:,} of {len(rows):,} — the saved "
                     f"list has them all")
        else:
            self.shown_lbl.configure(text=f"  {len(rows):,} files")

    # -- actions -------------------------------------------------------------

    def _save_csv(self):
        if not self.result:
            return
        stamp = datetime.now().strftime("%Y-%m-%d")
        chosen = filedialog.asksaveasfilename(
            title="Save the full list", defaultextension=".csv",
            initialfile=f"Scan {stamp}.csv",
            filetypes=[("CSV file", "*.csv")])
        if not chosen:
            return
        try:
            write_report(Path(chosen), self.result)
        except OSError as exc:
            messagebox.showerror("The file could not be written", str(exc))
            return
        self.status_lbl.configure(text=f"Saved to {Path(chosen).name}")
        reveal(Path(chosen))

    def _move(self):
        if not self.result or not self.result["candidates"]:
            return
        count, size = totals(self.result)["candidates"]
        root = self.result["root"]
        dest = root / QUARANTINE_NAME

        if not messagebox.askyesno(
                "Move these files?",
                f"{count:,} in-camera JPEGs, {human(size)}, will move to:\n\n"
                f"{dest}\n\n"
                f"Every one of them has a RAW of the same name in the same "
                f"folder. Files with no RAW, and your Lightroom exports, are "
                f"not included.\n\n"
                f"Nothing is deleted. Check the RAWs afterwards, then delete "
                f"that folder yourself."):
            return
        if not self.app.claim():
            return

        self.set_running(True)
        self.move_btn.configure(state="disabled")
        self.csv_btn.configure(state="disabled")
        self.rate = None
        q, stop = self.app.msgq, self.app.stop_event
        result = self.result

        def worker():
            def progress(phase, done, total):
                q.put(("clean:progress", (phase, done, total)))
            try:
                moved, freed, problems = move_to_quarantine(
                    root, dest, result, progress, stop)
                q.put(("clean:moved", (moved, freed, problems, dest)))
            except Exception as exc:  # noqa: BLE001
                q.put(("error", f"{type(exc).__name__}: {exc}"))

        threading.Thread(target=worker, daemon=True).start()

    def _move_finished(self, payload):
        moved, freed, problems, dest = payload
        self.app.release()
        self.set_running(False)
        self.eta_lbl.configure(text="")
        self.status_lbl.configure(text=f"Moved {moved:,} files, {human(freed)}.")
        self.csv_btn.configure(state="normal")
        self.move_btn.configure(state="disabled", text="Moved")

        note = (f"{moved:,} files, {human(freed)}, are now in:\n\n{dest}\n\n"
                f"Nothing has been deleted. Open a few RAWs from this folder "
                f"in Lightroom to confirm they are intact, then delete that "
                f"folder yourself.")
        if problems:
            note += (f"\n\n{len(problems)} could not be moved:\n"
                     + "\n".join(problems[:5]))
        messagebox.showinfo("Done", note)
        reveal(dest)


# --------------------------------------------------------------------------
# Verify — what an export keeps
# --------------------------------------------------------------------------

class VerifyView(ttk.Frame):

    title = "Verify"
    blurb = "Check what your Lightroom export keeps and what it drops."

    def __init__(self, master, app):
        super().__init__(master)
        self.app, self.theme = app, app.theme
        t, c = self.theme, self.theme.c

        head = ttk.Frame(self)
        head.pack(fill="x", pady=(0, t.MD))
        ttk.Label(head, text="Verify", style="Title.TLabel").pack(anchor="w")
        ttk.Label(head, text=self.blurb, style="Dim.TLabel").pack(
            anchor="w", pady=(2, 0))

        box = panel(self, t)
        box.pack(fill="x")
        inner = tk.Frame(box, background=c["panel"])
        inner.pack(fill="x", padx=t.MD, pady=t.MD)

        ttk.Label(inner, style="PanelDim.TLabel", wraplength=820,
                  justify="left",
                  text="Pick one in-camera JPEG and your export of the same "
                       "frame. Run this once to confirm your export preset is "
                       "not stripping anything you rely on."
                  ).pack(anchor="w", pady=(0, t.MD))

        self.cam_var = tk.StringVar()
        self.exp_var = tk.StringVar()
        for label, var in (("From camera", self.cam_var),
                           ("Your export", self.exp_var)):
            row = ttk.Frame(inner, style="Panel.TFrame")
            row.pack(fill="x", pady=(0, t.SM))
            ttk.Label(row, text=label, style="PanelDim.TLabel",
                      width=12).pack(side="left")
            ttk.Entry(row, textvariable=var).pack(
                side="left", fill="x", expand=True, padx=(0, t.SM))
            ttk.Button(row, text="Choose…",
                       command=lambda v=var: self._pick(v)).pack(side="left")

        run = ttk.Frame(self)
        run.pack(fill="x", pady=(t.MD, 0))
        ttk.Button(run, text="Compare", style="Primary.TButton",
                   command=self._run).pack(side="left")
        self.status_lbl = ttk.Label(run, text="", style="Dim.TLabel")
        self.status_lbl.pack(side="left", padx=(t.MD, 0))

        outwrap = panel(self, t)
        outwrap.pack(fill="both", expand=True, pady=(t.MD, 0))
        self.text = tk.Text(
            outwrap, wrap="none", font=(t.mono_family, t.f_small.cget("size")),
            background=c["raised"], foreground=c["text"],
            insertbackground=c["text"], relief="flat", borderwidth=0,
            padx=t.MD, pady=t.MD, highlightthickness=0)
        vsb = ttk.Scrollbar(outwrap, orient="vertical", command=self.text.yview)
        hsb = ttk.Scrollbar(outwrap, orient="horizontal", command=self.text.xview)
        self.text.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.text.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        outwrap.rowconfigure(0, weight=1)
        outwrap.columnconfigure(0, weight=1)

        self.text.insert("1.0",
                         "Nothing compared yet.\n\n"
                         "Choose two files above and press Compare.")
        self.text.configure(state="disabled")

    def _pick(self, var):
        chosen = filedialog.askopenfilename(
            title="Choose a JPEG",
            filetypes=[("JPEG", "*.jpg *.jpeg *.JPG *.JPEG"),
                       ("All files", "*.*")])
        if chosen:
            var.set(chosen)

    def _set_text(self, content: str):
        self.text.configure(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("1.0", content)
        self.text.configure(state="disabled")

    def _run(self):
        cam = Path(self.cam_var.get().strip())
        exp = Path(self.exp_var.get().strip())
        if not cam.is_file() or not exp.is_file():
            messagebox.showerror("Two files needed",
                                 "Choose both files, then compare again.")
            return
        self.status_lbl.configure(text="Reading…")
        self.update_idletasks()
        try:
            report = compare_report(cam, exp)
        except FileNotFoundError:
            self._set_text(EXIFTOOL_HELP)
            self.status_lbl.configure(text="exiftool is not installed.")
            return
        except subprocess.CalledProcessError as exc:
            self._set_text(f"exiftool could not read these files.\n\n{exc.stderr}")
            self.status_lbl.configure(text="Could not read them.")
            return
        self._set_text(report)
        self.status_lbl.configure(text="")

    def on_message(self, kind, payload):
        pass


# --------------------------------------------------------------------------
# The window
# --------------------------------------------------------------------------

class App:

    ORDER = [("survey", SurveyView), ("clean", CleanView), ("verify", VerifyView)]

    def __init__(self, root: "tk.Tk"):
        self.root = root
        self.settings = load_settings()
        self.theme = Theme(self.settings.get("appearance") or detect_appearance())
        apply_theme(root, self.theme)

        root.title(APP_NAME)
        root.geometry(self.settings.get("geometry", "1180x860"))
        root.minsize(980, 720)

        self.msgq: queue.Queue = queue.Queue()
        self.stop_event = threading.Event()
        self.busy = False

        c, t = self.theme.c, self.theme

        # --- left rail -----------------------------------------------------
        rail = tk.Frame(root, background=c["panel"], width=186)
        rail.pack(side="left", fill="y")
        rail.pack_propagate(False)

        brand = tk.Frame(rail, background=c["panel"])
        brand.pack(fill="x", padx=t.MD, pady=(t.LG, t.XL))
        mark = tk.Canvas(brand, width=22, height=22, highlightthickness=0,
                         background=c["panel"], bd=0)
        mark.pack(side="left", padx=(0, t.SM))
        # Two offset frames: the duplicate, and the one you keep.
        mark.create_rectangle(2, 2, 15, 15, outline=c["faint"], width=1.5)
        mark.create_rectangle(7, 7, 20, 20, outline=c["accent"], width=1.5)
        tk.Label(brand, text=APP_NAME, background=c["panel"],
                 foreground=c["text"], font=t.f_heading).pack(side="left")

        self.nav_buttons = {}
        for key, cls in self.ORDER:
            b = tk.Label(rail, text=cls.title, background=c["panel"],
                         foreground=c["dim"], font=t.f_body, anchor="w",
                         padx=t.MD, pady=9, cursor="hand2")
            b.pack(fill="x")
            b.bind("<Button-1>", lambda _e, k=key: self.show(k))
            self.nav_buttons[key] = b

        footer = tk.Frame(rail, background=c["panel"])
        footer.pack(side="bottom", fill="x", padx=t.MD, pady=t.MD)
        self.appearance_btn = tk.Label(
            footer, text=self._appearance_label(), background=c["panel"],
            foreground=c["faint"], font=t.f_small, cursor="hand2")
        self.appearance_btn.pack(anchor="w")
        self.appearance_btn.bind("<Button-1>", lambda _e: self.toggle_appearance())
        tk.Label(footer, text=f"Version {APP_VERSION}", background=c["panel"],
                 foreground=c["faint"], font=t.f_micro).pack(anchor="w",
                                                             pady=(t.XS, 0))

        # --- content -------------------------------------------------------
        body = ttk.Frame(root)
        body.pack(side="left", fill="both", expand=True)
        self.container = ttk.Frame(body)
        self.container.pack(fill="both", expand=True, padx=t.LG, pady=t.MD)

        self.views = {}
        for key, cls in self.ORDER:
            view = cls(self.container, self)
            self.views[key] = view

        self.current = None
        self.show(self.settings.get("view", "survey"))

        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.bind("<Escape>", lambda _e: self.cancel())
        root.after(100, self._poll)

    # -- navigation ---------------------------------------------------------

    def show(self, key: str):
        if key not in self.views:
            key = "survey"
        if self.current:
            self.views[self.current].pack_forget()
        self.views[key].pack(fill="both", expand=True)
        self.current = key
        c = self.theme.c
        for k, btn in self.nav_buttons.items():
            on = k == key
            btn.configure(foreground=c["text"] if on else c["dim"],
                          background=c["raised"] if on else c["panel"],
                          font=self.theme.f_bold if on else self.theme.f_body)

    # -- one job at a time ---------------------------------------------------

    def claim(self) -> bool:
        if self.busy:
            messagebox.showinfo(
                "Something is already running",
                "Wait for the current job to finish, or stop it first.")
            return False
        self.busy = True
        self.stop_event = threading.Event()
        return True

    def release(self):
        self.busy = False

    def cancel(self):
        if self.busy:
            self.stop_event.set()

    # -- events ---------------------------------------------------------------

    def _poll(self):
        try:
            while True:
                kind, payload = self.msgq.get_nowait()
                if kind == "error":
                    self.busy = False
                    for v in self.views.values():
                        if hasattr(v, "set_running"):
                            v.set_running(False)
                    messagebox.showerror("Something went wrong", payload)
                    continue
                target = kind.split(":", 1)[0]
                view = self.views.get(target)
                if view:
                    view.on_message(kind, payload)
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    # -- appearance ------------------------------------------------------------

    def _appearance_label(self) -> str:
        return ("Switch to light" if self.theme.mode == "dark"
                else "Switch to dark")

    def toggle_appearance(self):
        self.settings["appearance"] = ("light" if self.theme.mode == "dark"
                                       else "dark")
        self._persist()
        messagebox.showinfo(
            "Appearance changed",
            f"{APP_NAME} will open in "
            f"{self.settings['appearance']} mode next time you start it.")
        self.appearance_btn.configure(text=self._appearance_label())

    # -- lifecycle --------------------------------------------------------------

    def _persist(self):
        try:
            self.settings["geometry"] = self.root.geometry()
            self.settings["view"] = self.current
        except tk.TclError:
            pass
        save_settings(self.settings)

    def on_close(self):
        self._persist()
        self.root.destroy()


# ==========================================================================
# Command line
# ==========================================================================
#
# The same work without the window, for when Tk is unavailable or for
# running across many folders at once. Shares every function above, so the
# two modes can never disagree about what a duplicate is.

def cmd_scan(args) -> int:
    root = Path(args.folder).expanduser().resolve()
    if not root.is_dir():
        print(f"Not a folder: {root}", file=sys.stderr)
        return 1

    print(f"Scanning {root}")
    last = [0.0]

    def progress(phase, done, total):
        now = time.monotonic()
        if now - last[0] < 0.5 and done != total:
            return
        last[0] = now
        bar = f"{done:,} of {total:,}" if total else f"{done:,}"
        print(f"\r  {phase}: {bar}          ", end="", file=sys.stderr)

    result = scan_tree(root, progress, None, not args.this_folder_only)
    print(file=sys.stderr)

    t = totals(result)
    print()
    print(f"  Duplicates    {t['candidates'][0]:>8,}   {human(t['candidates'][1]):>11}"
          f"   can be moved")
    print(f"  Only copy     {t['orphans'][0]:>8,}   {human(t['orphans'][1]):>11}"
          f"   keep")
    print(f"  Your exports  {t['adobe'][0]:>8,}   {human(t['adobe'][1]):>11}"
          f"   keep")
    print(f"  Lone RAWs     {t['raw_only'][0]:>8,}")
    print()

    if result["orphans"]:
        print(f"{len(result['orphans']):,} JPEGs have no RAW of the same name in "
              f"their folder,")
        print("so for those frames the JPEG is the only copy. They are left alone.")
        for jpeg, _size in result["orphans"][:args.list_limit]:
            print(f"  {jpeg}")
        if len(result["orphans"]) > args.list_limit:
            print(f"  and {len(result['orphans']) - args.list_limit:,} more — "
                  f"see the report")
        print()

    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    report = Path(args.report) if args.report else root / f"Scan {stamp}.csv"
    write_report(report, result)
    print(f"Full list written to: {report}")

    n, size = t["candidates"]
    if not args.move:
        if n:
            print()
            print("Nothing was moved. Check the list, then run again with --move "
                  "--yes")
        return 0

    dest = root / QUARANTINE_NAME
    if not args.yes:
        print()
        print(f"Would move {n:,} files ({human(size)}) to:")
        print(f"  {dest}")
        print("Add --yes to actually move them.")
        return 0

    print()
    print(f"Moving {n:,} files to {dest}")
    moved, freed, problems = move_to_quarantine(root, dest, result)
    print(f"Moved {moved:,} files, {human(freed)}.")
    if problems:
        print(f"{len(problems)} could not be moved:")
        for line in problems[:5]:
            print(f"  {line}")
    print()
    print("Nothing has been deleted. Open a few RAWs in Lightroom to confirm")
    print("they are intact, then delete the quarantine folder yourself.")
    return 0


def cmd_survey(args) -> int:
    parent = Path(args.folder).expanduser().resolve()
    if not parent.is_dir():
        print(f"Not a folder: {parent}", file=sys.stderr)
        return 1

    last = [0.0]

    def progress(phase, done, total, label="", pos=None):
        now = time.monotonic()
        if now - last[0] < 0.5 and phase != "done":
            return
        last[0] = now
        if phase == "counting":
            msg = f"Counting folder {pos or 0} of {total}: {done:,} JPEGs found"
        elif phase == "reading":
            msg = f"Reading {done:,} of {total:,} JPEGs"
        else:
            msg = "Done"
        print(f"\r  {msg}          ", end="", file=sys.stderr)

    rows = build_inventory(parent, args.depth, progress)
    print(file=sys.stderr)

    if not rows:
        print(f"No folders inside {parent} at depth {args.depth}.")
        print("Try --depth 2 if that folder holds year folders.")
        return 0

    print()
    print(f"{'folder':<36}{'status':<21}{'to reclaim':>12}{'JPEGs':>8}")
    print("-" * 77)
    for r in rows:
        print(f"{r['folder'][:35]:<36}{r['status']:<21}"
              f"{human(r['reclaim_bytes']):>12}{r['candidates']:>8,}")
    print("-" * 77)

    todo = sum(1 for r in rows if r["status"] == STATUS_TODO)
    pend = sum(1 for r in rows if r["status"] == STATUS_PENDING)
    done = sum(1 for r in rows if r["status"] == STATUS_DONE)
    total = sum(r["reclaim_bytes"] for r in rows)
    print(f"{len(rows):,} folders: {todo} to do, {pend} awaiting checks, "
          f"{done} done. {human(total)} still to reclaim.")

    stamp = datetime.now().strftime("%Y-%m-%d")
    out = (Path(args.output) if args.output
           else parent / f"Photo folders {stamp}.xlsx")
    written, kind = save_inventory(out, rows, parent)
    print()
    if kind == "csv" and out.suffix.lower() == ".xlsx":
        print("openpyxl is not installed, so this was saved as CSV.")
        print("For a formatted workbook:  pip3 install openpyxl")
    print(f"Written to: {written}")
    return 0


def cmd_compare(args) -> int:
    camera = Path(args.camera_jpeg).expanduser().resolve()
    export = Path(args.export_jpeg).expanduser().resolve()
    for path in (camera, export):
        if not path.is_file():
            print(f"Not a file: {path}", file=sys.stderr)
            return 1
    try:
        print(compare_report(camera, export))
    except FileNotFoundError:
        print(EXIFTOOL_HELP, file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as exc:
        print(f"exiftool failed: {exc.stderr}", file=sys.stderr)
        return 2
    return 0


def build_parser() -> "argparse.ArgumentParser":
    me = Path(__file__).name
    parser = argparse.ArgumentParser(
        prog=me,
        description=f"{APP_NAME} — {APP_BLURB}. Run with no arguments to open "
                    f"the window.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""examples:
  {me}                                   open the window
  {me} survey "/Volumes/Archive/2026"    which folders still have work
  {me} scan "/Volumes/Archive/2026/Aug"  look at one folder, change nothing
  {me} scan "…/Aug" --move --yes         move that folder's duplicates aside
  {me} compare DSC01234.JPG export.jpg   what your export preset keeps
""")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("survey",
                       help="list folders and which still hold duplicates")
    p.add_argument("folder", help="the folder that holds your shoots")
    p.add_argument("--depth", type=int, default=1,
                   help="folders this many levels down become one row "
                        "(default 1)")
    p.add_argument("-o", "--output", metavar="FILE", default=None,
                   help="where to write the .xlsx or .csv")
    p.set_defaults(func=cmd_survey)

    p = sub.add_parser("scan", help="scan one folder and optionally clean it")
    p.add_argument("folder", help="the folder to scan")
    p.add_argument("--move", action="store_true",
                   help="nominate the move; needs --yes as well")
    p.add_argument("--yes", action="store_true",
                   help="actually move the files")
    p.add_argument("--this-folder-only", action="store_true",
                   help="ignore subfolders")
    p.add_argument("--report", metavar="FILE", default=None,
                   help="where to write the full list")
    p.add_argument("--list-limit", type=int, default=25,
                   help="only-copy files to print (default 25)")
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("compare",
                       help="diff a camera JPEG against your export of it")
    p.add_argument("camera_jpeg")
    p.add_argument("export_jpeg")
    p.set_defaults(func=cmd_compare)

    return parser


# ==========================================================================
# Starting up
# ==========================================================================

RELAUNCH_FLAG = "DOUBLETAKE_RELAUNCHED"

TK_TEST = "import sys,tkinter; sys.exit(0 if tkinter.TkVersion >= 8.6 else 1)"


def _can_draw(python: str) -> bool:
    """Can this interpreter open a window?"""
    try:
        return subprocess.run([python, "-c", TK_TEST],
                              stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL,
                              timeout=20).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _python_candidates() -> list:
    """Interpreters worth trying, best first."""
    out = []
    if sys.platform == "darwin":
        try:
            prefix = subprocess.run(["brew", "--prefix"], capture_output=True,
                                    text=True, timeout=10).stdout.strip()
            if prefix:
                out.append(f"{prefix}/bin/python3")
        except (OSError, subprocess.SubprocessError):
            pass
        out += ["/opt/homebrew/bin/python3", "/usr/local/bin/python3"]
        out += sorted(
            glob.glob("/Library/Frameworks/Python.framework/Versions/3.*/bin/python3"),
            reverse=True)
    elif sys.platform == "win32":
        out += ["py", "python", "python3"]
        base = os.environ.get("LOCALAPPDATA", "")
        if base:
            out += sorted(
                glob.glob(os.path.join(base, "Programs", "Python", "*",
                                       "pythonw.exe")), reverse=True)
    else:
        out += ["python3"]
    out += [f"python3.{v}" for v in range(15, 8, -1)]

    seen, unique = set(), []
    for c in out:
        if c and c not in seen and c != sys.executable:
            seen.add(c)
            unique.append(c)
    return unique


def ensure_window_capable() -> None:
    """
    If this interpreter cannot draw a window, find one that can and hand over.

    A virtual environment, or Apple's built-in Python, routinely has a Tk too
    old to render anything — the window opens blank or not at all. Rather
    than making the person work out which of the several Pythons on their
    machine is the right one, go and find it. The environment flag stops this
    looping if the replacement turns out to be no better.
    """
    if TK_AVAILABLE and tk.TkVersion >= 8.6:
        return
    if os.environ.get(RELAUNCH_FLAG):
        return

    for candidate in _python_candidates():
        if not _can_draw(candidate):
            continue
        env = dict(os.environ)
        env[RELAUNCH_FLAG] = "1"
        # A venv on PATH would otherwise win again inside the new process.
        env.pop("VIRTUAL_ENV", None)
        env.pop("PYTHONHOME", None)
        script = str(Path(__file__).resolve())
        print(f"Starting with {candidate}", file=sys.stderr)
        try:
            if sys.platform == "win32":
                raise OSError  # execv replaces argv[0] awkwardly on Windows
            os.execvpe(candidate, [candidate, script] + sys.argv[1:], env)
        except OSError:
            try:
                sys.exit(subprocess.run([candidate, script] + sys.argv[1:],
                                        env=env).returncode)
            except (OSError, subprocess.SubprocessError):
                continue
    # Nothing better exists; main() explains what to install.


NO_TK_MESSAGE = """
---------------------------------------------------------------------------
  {name} needs a Python that can draw a window, and could not find one.

  You are running:
    {exe}
{why}
  Install a current Python:

{fix}
  Then start it the same way as before.

  You can still use it without a window. Try:

    {me} survey "{example}"
---------------------------------------------------------------------------
"""


def _no_tk_detail():
    in_venv = sys.prefix != getattr(sys, "base_prefix", sys.prefix)
    if in_venv:
        why = (f"\n  This is a virtual environment. It borrows its window "
               f"support from\n  the Python that created it:\n"
               f"    {sys.base_prefix}\n")
    elif sys.platform == "darwin":
        why = ("\n  On macOS this is usually Apple's built-in Python, whose "
               "graphics\n  library dates from 2010 and no longer works.\n")
    else:
        why = ""

    if sys.platform == "darwin":
        fix = "    brew install python python-tk\n"
        example = "/Volumes/Archive/2026"
    elif sys.platform == "win32":
        fix = ("    Download from python.org and tick\n"
               "    [x] Add python.exe to PATH on the first screen\n")
        example = r"D:\Photos\2026"
    else:
        fix = "    sudo apt install python3-tk\n"
        example = "~/Photos/2026"
    return why, fix, example


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv

    # With arguments this is a command-line tool and needs no window at all.
    if argv:
        parser = build_parser()
        args = parser.parse_args(argv)
        if not getattr(args, "command", None):
            parser.print_help()
            return 0
        return args.func(args)

    ensure_window_capable()

    if not TK_AVAILABLE or tk.TkVersion < 8.6:
        why, fix, example = _no_tk_detail()
        print(NO_TK_MESSAGE.format(name=APP_NAME, exe=sys.executable, why=why,
                                   fix=fix, me=Path(__file__).name,
                                   example=example))
        return 1

    root = tk.Tk()
    App(root)
    root.update_idletasks()
    root.lift()
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
