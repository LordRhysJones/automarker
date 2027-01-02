# How AutoMarker works with RadioBOSS

Everything here was established on a real installation, RadioBOSS Standard 7.2.5.0, by changing values in
RadioBOSS's own Track Tool and by playing test files. Nothing is assumed from names alone.

## Where markers are stored

RadioBOSS setting *General > Additional track information* decides:

| Storage | Supported | Why |
|---|---|---|
| Database (SQLite), shared or dedicated | Yes | `%APPDATA%\djsoft.net\tracks.db`, or `tracks.db` in the settings folder |
| APEv2 tag | No | Lives inside the audio files, which AutoMarker never modifies |
| MySQL, `.rbdata` files | No | Not available for verification here |

The settings folder is `%APPDATA%\djsoft.net\RadioBOSS_<id>`; the id comes from `uid.ini` beside `radioboss.exe`.

AutoMarker writes only if the database reports layout version **12** and has every expected column. After a RadioBOSS
update that changes the layout, it refuses to write rather than guess. `SUPPORTED_SCHEMA` in
`automarker/playout/radioboss/store.py` may be raised after the checks at the end of this page have been repeated.

## Marker values

Table `tracks2`, whole milliseconds, `-1` = not set. Rows RadioBOSS created but never filled have `NULL`.

| Marker | Column | Measured from |
|---|---|---|
| Start / End | `cuein` / `cueout` | start of file |
| Intro | `intro` | start |
| Fade In | `fadein` | start (position where the fade-in is complete) |
| Mix Start | `mixstart` | start; needs Start |
| Hook In / Hook Out | `hookin` / `hookout` (text) | start |
| Outro | `outro` | **end of file** |
| Fade Out | `fadeout` | **end of file** (position where the fade-out begins) |
| Mix | `mixpoint` | **end of file** |

The next track starts when the current one reaches *Mix*, earlier by (*Mix Start* − *Start*) of the next track.

Most tracks that were only added to a playlist have a row with `valid` and every other column `NULL`. When the first
marker is written to such a row, its empty columns get the same neutral defaults RadioBOSS itself writes (`valid` = 1,
empty text, 0, `voiceins` = "-1"). Columns that already hold a value are never changed. Restoring a backup resets the
markers; those neutral defaults stay.

"End of file" uses RadioBOSS's own track length (`taginfo.length`), which is why the analysis is tied to it and a track
whose length changed is analysed again.

One audio file can have two rows (`z:\x` and `z:\\x`). Both are written and both are verified.

## Writing and verification

1. Read the current values of all rows of the file.
2. Save them as a backup in AutoMarker's own database.
3. Open a transaction, check that the values are still those of step 1, change only the marker columns, commit.
4. Open a **new** connection, read the values back and compare each marker (default tolerance 1 ms, "not set" must
   match exactly).
5. Write markers that differ again, up to the configured number of retries, verifying every time.
6. At the end of a run, read everything once more.

If the track was edited in RadioBOSS between steps 1 and 3, nothing is overwritten.

## The Remote API

For markers it is optional and read-only (`status`, `readtag`); the scheduler is changed through it, see
[SYNDICATED_SHOWS.md](SYNDICATED_SHOWS.md). RadioBOSS starts it only when a password is set (Settings > API).
`writetag` is not used: it takes the complete tag, so it could alter titles and the audio files. Differences reported
through the API count as failures only after it has proved, on a track that already has markers, that it reports the
same numbers as the database.

## Checks that were made by hand

| Check | Result |
|---|---|
| Values entered in Track Tool against the database | Table above |
| Markers written while RadioBOSS was running, then playing the track | Used at once; kept when the play count changed |
| Restart of RadioBOSS after marking the whole library | All 4,216 markers in 764 rows unchanged |
| Database before against after the library run | Only marker columns and the neutral defaults above changed |
| Three test tones with Mix and Mix Start, really played | Next tracks began after 8 s and 11 s, exactly as calculated |
| Track length in RadioBOSS against FFmpeg, 14 files | Equal within 1 ms |

References: [Additional information storage](https://manual.djsoft.net/radioboss/en/additional-information-storage.htm),
[Track Tool](https://manual.djsoft.net/radioboss/en/track_tool.htm),
[Remote control API](https://manual.djsoft.net/radioboss/en/remote_controlapi.htm)
