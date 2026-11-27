# DoubleTake

**Find the JPEGs your RAWs already cover.**

If your camera shoots RAW + JPEG and you edit from the RAW, every frame is
written to disk twice and you only ever use one of them. On a full shoot day
that is tens of gigabytes of pure duplication, repeated at every event.

DoubleTake finds those duplicate JPEGs and moves them out of the way. It never
deletes anything, and it never touches a frame whose JPEG is the only copy.

Tested on macOS and Windows. Needs Python 3.8+ with Tcl/Tk 8.6 or newer — if the
Python you start it with can't draw a window, it finds one that can and hands over.

![The Survey screen — which folders still hold duplicates](docs/survey.png)

![The Clean screen — only the green part of the bar is ever moved](docs/clean.png)

---

## The rule it follows

A JPEG is only disposable if its RAW master is **provably sitting right next to
it**. Everything else is machinery to establish "provably".

1. **Pairing is per folder.** `DSC01234.ARW` and `DSC01234.JPG` in the same
   folder are a pair. The same filename in a *different* folder is not — cameras
   recycle numbers after 9999, so a same-named RAW from another shoot must never
   vouch for this JPEG.

2. **Editor exports are identified and left alone.** Filename matching cannot
   tell a camera JPEG from your Lightroom export of the same frame, so
   DoubleTake reads the first 64 KB of each JPEG — the metadata, never the image
   data — and looks for markers only Adobe software writes.

3. **Nothing is deleted.** Files judged removable are *moved* into a
   `_QUARANTINE_camera_jpegs` folder with your folder structure mirrored inside
   it. You verify, then delete that folder yourself. No code path in this
   program calls a delete.

### The four verdicts

| Verdict | What it means |
|---|---|
| **Duplicate** | In-camera JPEG with a RAW of the same name in the same folder. Safe to move. |
| **Only copy** | A JPEG with no RAW sibling — usually a card hiccup. Left alone. |
| **Your export** | Written by Lightroom or Photoshop. Left alone. |
| **Lone RAW** | A RAW with no matching JPEG. Informational. |

Only the first is ever moved.

---

## Installing

You need Python 3.8 or newer with Tcl/Tk **8.6 or newer**. Nothing else is
required.

**macOS**

```sh
brew install python python-tk
```

Check the Tk version — Apple's built-in Python ships a Tk from 2010 that opens
blank windows on current macOS:

```sh
$(brew --prefix)/bin/python3 -c "import tkinter; print(tkinter.TkVersion)"
```

If that prints 8.5, you are running Apple's Python. Call Homebrew's by its full
path, or add a shortcut:

```sh
echo 'alias py="$(brew --prefix)/bin/python3"' >> ~/.zshrc && source ~/.zshrc
```

**Windows**

Install Python from [python.org](https://www.python.org/downloads/) and tick
**"Add python.exe to PATH"** on the first installer screen. Windows builds have
shipped Tk 8.6 for years. Rename the file to `doubletake.pyw` to launch it
without a console window.

**Linux**

```sh
sudo apt install python3-tk
```

**Optional extras**

| Package | Needed for |
|---|---|
| `openpyxl` | Formatted Excel output. Without it the survey saves as CSV. |
| `exiftool` | The Verify screen. The rest of the app does not use it. |

```sh
pip3 install openpyxl
brew install exiftool          # or: winget install OliverBetz.ExifTool
```

---

## Running

**One file.** `doubletake.py` is the whole program — window and command line
both. Put it wherever you like.

| Platform | How |
|---|---|
| macOS | `python3 doubletake.py` from Terminal |
| Windows | Rename it to `doubletake.pyw` and double-click |

### Or as a real application

Each platform has a build script that turns `doubletake.py` into something you
click. Run it once; after that you never touch Terminal or cmd again.

**macOS** — put `Build-Mac-app.sh` next to `doubletake.py` and run:

```sh
bash "Build-Mac-app.sh"
```

You get `DoubleTake.app` with its icon. Drag it to Applications. The script
clears the quarantine flag on what it builds, so Gatekeeper will not block it —
that only happens to apps *downloaded* rather than built on the machine.

The Mac app still needs Python installed, since it runs the bundled script.

**Windows** — put `Build-Windows-app.bat` next to `doubletake.py` and
double-click it. Two files, nothing else; the icon travels inside the script.
It installs PyInstaller and builds `dist\DoubleTake.exe`.

Windows shows *"The publisher could not be verified"* the first time, because
the file came from the internet. Click **Run**. To stop it asking again,
untick *Always ask before opening this file*, or right-click the .bat →
**Properties** → **Unblock**.

The only thing installed is `pyinstaller`, a Python package. No admin rights,
nothing system-wide, and `pip uninstall pyinstaller` removes it.

That exe is fully standalone — **no Python needed**, on that PC or any other
you copy it to. Move it where you like and delete everything else.

Windows Defender occasionally flags a freshly built PyInstaller exe. It is a
known false positive from how PyInstaller packs itself; "Allow on device"
clears it.

> A Windows `.exe` has to be compiled on Windows, so it cannot be handed to you
> prebuilt the way the Mac bundle can. That is what the build script is for.

It does not matter which Python you start it with. If that one cannot draw a
window — an old system Python, or an active virtual environment — it finds one
that can and hands over automatically. This is the single commonest reason
Python GUI tools refuse to open, so the app deals with it rather than making
you diagnose it.

For a one-word command on macOS:

```sh
echo "alias dt='python3 $HOME/Downloads/doubletake.py'" >> ~/.zshrc
source ~/.zshrc
```

Then `dt` opens it from anywhere.

### Command line

Arguments switch it to the command line; no window, no Tk needed.

```sh
python3 doubletake.py survey "/Volumes/Archive/2026"    # what is left to do
python3 doubletake.py scan "/Volumes/Archive/2026/Aug"  # look at one folder
python3 doubletake.py scan "…/Aug" --move --yes         # move duplicates aside
python3 doubletake.py compare DSC01234.JPG export.jpg   # what exports keep
```

| Option | Effect |
|---|---|
| `--move` | Nominate the move. Without `--yes` it still only previews. |
| `--yes` | Actually move the files. Both are needed. |
| `--this-folder-only` | Ignore subfolders. |
| `--depth N` | *survey*: which folder level becomes one row. Default 1. |
| `-o FILE` | *survey*: where to write the spreadsheet. |
| `--report FILE` | *scan*: where to write the full list. |

### Survey — what is left to do

Point it at the folder holding your shoots. It reads each one and assigns a
status, so your progress tracks itself rather than being something you maintain
by hand.

- **To do** — duplicates still there, with the space they are holding
- **Quarantine pending** — already processed, still needs checking and deleting
- **Done** — clean
- **No photos** — admin folders, exports-only folders

Save it as a spreadsheet to get a work queue: one row per folder with counts,
sizes and empty *Checked* and *Notes* columns, filterable, plus a summary sheet.

Double-click any folder to open it on the Clean screen.

### Clean — one folder at a time

Scan a folder, read the proportion bar, move the duplicates aside. The bar shows
what the folder is made of by size, so you can see the protected files sitting
next to the removable ones rather than taking it on faith.

Everything before the move button is read-only. You can scan an entire drive
just to see the number.

### Verify — what your export preset keeps

Pick an in-camera JPEG and your export of the same frame. Shows what the export
keeps, drops, adds and changes, leading with the fields you would ever search or
sort by. Run it once to confirm your preset is not stripping metadata you rely
on.

For the record: a Lightroom export keeps all standard EXIF — camera, lens,
shutter, aperture, ISO, capture date. What it drops is the manufacturer's
proprietary MakerNotes, which stay in the RAW regardless.

---

## Formats recognised

| Make | Extensions |
|---|---|
| Sony | `.arw` `.sr2` `.srf` |
| Canon | `.cr2` `.cr3` `.crw` |
| Nikon | `.nef` `.nrw` |
| Fujifilm | `.raf` |
| Olympus / OM | `.orf` |
| Panasonic | `.rw2` |
| Pentax, Adobe | `.pef` `.dng` |
| Samsung | `.srw` |
| Hasselblad, Phase One | `.3fr` `.iiq` |

Adding one is a single line in `RAW_EXT`.

---

## Before you run it on an archive

These scripts are careful, but an archive that exists in exactly one copy is the
real exposure — a drive fault during any large file operation does not care how
careful the software is. **Mirror the drive before the cleanup, not after.**

And if your camera is still set to RAW + JPEG, turn it off. This tool clears a
backlog; the camera setting is what stops the backlog coming back. Keep it on
only if you need a JPEG straight to your phone for same-day posting — and if so,
set the JPEG size to Small or Medium, or write it to a second card slot you can
wipe freely.

---

## Notes

- Neither script touches the network or needs admin rights.
- Settings (last folders, appearance, window size) are remembered in your
  platform's usual config location.
- Windows has a legacy 260-character path limit; files that exceed it are
  reported by name rather than failing silently.
- `Esc` stops a running job.

## Field guide

A six-page PDF covering setup, the three screens, what the colours mean and
troubleshooting, laid out for printing or reading offline:
[docs/DoubleTake_Guide.pdf](docs/DoubleTake_Guide.pdf).

## Licence

MIT — see [LICENSE](LICENSE).
