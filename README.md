# RadioBOSS AutoMarker

Listens to every song in a RadioBOSS library, works out Start, Mix Start, Fade In, Intro, Outro, Fade Out, Mix and End,
writes them to RadioBOSS and reads every one of them back. Everything runs on this computer. Audio files are only read.

## Install

Run `dist\RadioBOSS AutoMarker Setup 1.0.0.exe`. It is the only file needed: no Python, no administrator rights, no
internet connection. Install it under the Windows account that uses RadioBOSS, on 64-bit Windows 10 or 11, with about
5 GB free.

- Windows may say the publisher is unknown, because the installer is not signed: *More info > Run anyway*.
- Setup asks where to keep settings and history. **If you have used AutoMarker before, choose that `data` folder.** With
  a new, empty folder, markers AutoMarker wrote earlier count as your own and are left as they are.
- To update, run the newer installer. Updating and uninstalling leave the settings and history folder alone.
- Silent: `"RadioBOSS AutoMarker Setup 1.0.0.exe" /VERYSILENT /DIR="..." /DATADIR="..."`

## Start

Open *RadioBOSS AutoMarker* from the Start menu. Without installing: `dist\RadioBOSS AutoMarker\RadioBOSS AutoMarker.exe`,
or from source `.venv\Scripts\pythonw.exe -m automarker`.

Press **ANALYSE & AUTO-MARK ENTIRE LIBRARY**. You can pause, stop or close the program at any time, and continue later.
RadioBOSS may stay open.

## Good to know

- **Your own markers are kept.** A marker counts as yours if its value is not the one AutoMarker last verified. Switch
  this off under *Settings > Automatic markers*.
- **Not every song needs every marker.** A song that fades by itself gets no Fade Out; an instrumental gets no Intro.
- **Markers with low confidence are not written.** Find them in *Music Library* with the filter "Low confidence or needs
  review", and decide in the *Waveform Editor*.
- **The first track takes longer**: up to a minute while the vocal detection loads, and about two minutes the first time
  a newly built program runs, while Windows checks its files. After that about 3 seconds per track.
- **Undo** is under *Verification & Logs > Backups & restore*, per track or for a whole run. Each run also starts with a
  full copy of RadioBOSS's database in `snapshots` in the data folder.
- **Jingles, voice tracks, files under 60 s and over 20 min are left out.** Change the rules in *Settings*.
- Music that RadioBOSS has not seen yet is added with *Music Library > Add folder*.
- The graphics card is used to separate vocals. Without an NVIDIA card it works too, but takes several times longer.

## Parts

| Folder | Content |
|---|---|
| `automarker/radioboss` | Finding RadioBOSS, reading, writing, verifying |
| `automarker/analysis` | Decoding, loudness, beats, sections, vocals |
| `automarker/recommend.py` | From measurements to markers, confidence and reasons |
| `automarker/processor.py` | Bulk runs, retries, resuming, restoring |
| `automarker/ui` | The desktop interface |
| `data` | Settings, queue, analysis cache, change log, backups |
| `docs/RADIOBOSS_INTEGRATION.md` | How RadioBOSS stores markers, and how that was checked |

Command line: `automarker-cli.exe status | process | resume | restore <run> | show <file>`

Tests: `.venv\Scripts\python.exe -m pytest` (under a minute, they never touch the real RadioBOSS database)

Build: `packaging\build.ps1` makes the program folder and the installer (needs Inno Setup in `tools\innosetup`)
