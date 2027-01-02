# AutoMarker

Listens to every song in a radio playout library, works out Start, Mix Start, Fade In, Intro, Outro, Fade Out, Mix and
End, saves them for your playout software and reads every one of them back. Everything runs on your own computer. Audio
files are only read. One optional feature for syndicated shows can send audio to a recognition service; it is off until
you enter a key for it.

## Supported playout software

| Software | How markers get there | State |
|---|---|---|
| RadioBOSS 7 (SQLite database) | Written directly | Tested with RadioBOSS 7.2.5.0 and a library of 645 songs |
| RadioDJ (MySQL / MariaDB) | Written directly | New |
| mAirList | Written to `.mmd` files beside the audio files | New |
| PlayIt Live with the Remote Management module | Written through its Control API | New |
| PlayIt Live without it | CSV export and import | New |
| SAM Broadcaster (MySQL / MariaDB) | Written directly | New |
| Myriad Playout 6.8.2 or newer | File for Myriad's *Update Media* wizard | New |
| StationPlaylist | Command file for its own Track Tool | New |
| Anything else | CSV with all markers | New |

**New** means: built from publicly available information and tested against stand-ins (a real MariaDB server, a fake API,
sample files), but **not yet with the real program**. Back up first, let AutoMarker mark a few songs, and check them in
your playout software before you do the whole library. [docs/PLAYOUT_TOOLS.md](docs/PLAYOUT_TOOLS.md) says what is known
about each format, where that comes from, and what is still a guess.

### Something is wrong?

Open *Playout Software*, press **Copy details for a bug report**, and paste the result into a new issue together with
what you expected to see. It contains no passwords, but it does contain a few file names and cue points: read it before
you post it.

## Install

Run `AutoMarker-Setup-<version>.exe`. No Python, administrator rights or internet connection are needed. Install it under
the Windows account that uses the playout software, on 64-bit Windows 10 or 11, with about 5 GB free.

- Windows may say the publisher is unknown, because the installer is not signed: *More info > Run anyway*.
- Setup asks where to keep settings and history. **If you have used AutoMarker before, choose that folder.** With a new,
  empty folder, markers AutoMarker wrote earlier count as your own and are left as they are.
- To update, run the newer installer, also over *RadioBOSS AutoMarker 1.0*. Updating and uninstalling leave the settings
  and history folder alone.
- Silent: `AutoMarker-Setup-<version>.exe /VERYSILENT /DIR="..." /DATADIR="..."`

## Use

Choose your playout software when AutoMarker starts for the first time (later under *Playout Software*), then press
**ANALYSE & AUTO-MARK ENTIRE LIBRARY**. You can pause, stop or close the program at any time, and continue later. For
software that imports a file, press *Export* on the page *Playout Software* afterwards.

- **Your own markers are kept.** A marker counts as yours if its value is not the one AutoMarker last verified. Most
  playout programs also set cue points by themselves, which cannot be told apart from yours, so AutoMarker asks once
  whether to replace them or only fill in what is missing.
- **Not every song needs every marker.** A song that fades by itself gets no Fade Out; an instrumental gets no Intro.
  Markers your playout software has no place for are not offered.
- **Markers with low confidence are not written.** Find them in *Music Library* with the filter "Low confidence or needs
  review", and decide in the *Waveform Editor*.
- **The first track takes longer**: up to a minute while the vocal detection loads, and about two minutes the first time
  a newly installed version runs, while Windows checks its files. After that about 3 seconds per track.
- **Undo** is under *Verification & Logs > Backups & restore*, per track or for a whole run. Each run also starts with a
  complete copy of the stored markers in `snapshots` in the data folder.
- **Jingles, voice tracks, files under 60 s and over 20 min are left out.** Change the rules in *Settings*.
- The graphics card is used to separate vocals. Without an NVIDIA card it works too, but takes several times longer.

## Syndicated shows (RadioBOSS only)

AutoMarker can also look after weekly shows. It picks up each new episode, finds the songs of its text track list in the
audio, writes a cue file so RadioBOSS shows the right titles, and schedules the show while rotation and ads pause. The page
*RadioBOSS Scheduler* shows and changes RadioBOSS's events. This needs RadioBOSS's API and is new: it was
tried with RadioBOSS 7.2.5.0, but not at a live station yet. See [docs/SYNDICATED_SHOWS.md](docs/SYNDICATED_SHOWS.md).

Command line: `automarker-cli.exe [--tool <id>] status | process | resume | restore <run> | show <file> | export <file>`

## Parts

| Folder | Content |
|---|---|
| `automarker/playout` | One module per playout tool: finding it, reading, writing, verifying. `base.py` is what they share |
| `automarker/analysis` | Decoding, loudness, beats, sections, vocals |
| `automarker/recommend.py` | From measurements to markers, confidence and reasons |
| `automarker/processor.py` | Bulk runs, retries, resuming, restoring |
| `automarker/shows` | Syndicated shows: episodes, track lists, finding songs, cue files |
| `automarker/ui` | The desktop interface |
| `docs` | How each tool stores markers, and how that was checked |

To add a playout tool, subclass `Store` and `PlayoutService` from `automarker/playout/base.py` and add the service to
`TOOLS` in `automarker/playout/__init__.py`. Queue, verification, backups and interface then work without further changes.

## Run from source

Needs 64-bit Windows and Python 3.12. Put `ffmpeg.exe` and `ffprobe.exe` in `tools\ffmpeg` or on the PATH.

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m automarker
```

Tests: `.venv\Scripts\python.exe -m pytest` (they never touch a real playout library). The RadioDJ and SAM tests need a
portable MariaDB unpacked in `tools\mariadb` and are skipped without it.

## Build

`packaging\build.ps1` makes the program folder and the installer. It needs:

- `tools\ffmpeg`: a Windows build of FFmpeg with its `LICENSE` file
- `tools\innosetup`: Inno Setup 6
- `models\hub`: the vocal separation weights. Create an empty `models` folder and analyse one song from source; they are
  downloaded into it

## Third-party parts

Names of playout programs belong to their owners; AutoMarker is not affiliated with or endorsed by any of them. The
installer contains, among others, Python, Qt for Python (LGPL), FFmpeg (GPL or LGPL, depending on the build used),
PyTorch with NVIDIA CUDA libraries, librosa, and the Hybrid Demucs weights published with torchaudio. Each keeps its own
licence.
