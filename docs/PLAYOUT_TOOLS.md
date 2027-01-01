# How other playout tools store markers

RadioBOSS has [its own page](RADIOBOSS_INTEGRATION.md), because it is the only tool that could be tested with the real
program. Everything below comes from public documentation, forum posts and open-source programs. Each section says what is
known, where from, and what is still assumed. **If you can confirm or correct an assumption, please open an issue.**

AutoMarker's markers are positions from the start of the file. In every tool:

- only the cue fields are changed, everything else in the record is kept as it was;
- if the record changed since it was read, nothing is overwritten;
- after writing, the value is read back from the tool's storage and compared;
- a record that does not look as described here is refused, not guessed at.

## Overview

| AutoMarker | RadioDJ | SAM | mAirList | Myriad | PlayIt Live | StationPlaylist |
|---|---|---|---|---|---|---|
| Start | `sta` | `c` | `CueIn` | `AudioStartms` | Cue In | `Cue` |
| Fade In | `fin` (length) | – | `FadeIn` | – | – | – |
| Intro | `int` | `i` | `Ramp1` | `IntroEndms` | Intro | `Intro` (length from Cue) |
| Outro | `out` | `o` | `Outro` | – | – | – |
| Fade Out | `fou` (length) | – | `FadeOut` | – | – | – |
| Mix (next starts) | `xta` | `x` with `xf=1` | `StartNext` | `Extroms` | Cue Out | `Segue` |
| End | `end` | `e` | `CueOut` | `AudioEndms` | – | – |
| Hook (only when set by hand) | `hin`, `hou` | – | `HookIn`, `HookOut` | `HookStartms`, `HookEndms` | Hook Start, Hook End | – |

Mix Start exists only in RadioBOSS.

## RadioDJ

Table `songs`, column `cue_times`, for example

`&sta=0.246&int=62.883&out=223.242&xta=237.970&end=239.193&fin=0&fou=1.223`

- Seconds with a decimal point. Keys that are missing are not set. RadioDJ uses the first occurrence of a key.
- The crossfade lies between `xta` (next track starts) and `end`.
- `duration` is the playing time between the cue points, `original_duration` the whole file. AutoMarker keeps `duration` in
  step if it matched the cue points before, and leaves it alone if it did not.

Assumed: positions count from the start of the file, not from `sta`; `fin` and `fou` are fade lengths (in every example seen
with a fade, `fou` is `end − xta`). Unknown: whether a running RadioDJ notices changes to a track that is already in its playlist.
The RadioDJ team calls direct database changes unsupported.

Sources: radiodj.ro community topics 4592, 6492, 9038, 12368, 13771, 14250, 14943 and 15231; the open-source programs
AdScheduler-pour-Radio-DJ and SAMBC2RadioDJ.

## SAM Broadcaster

Table `songlist`, column `xfade`, for example `&c=1232&e=241788&i=25425&o=235141`, in milliseconds.

- `c` start, `e` end, `i` intro, `o` outro, `x` crossfade point. A negative `x` counts from the end.
- `xf` is the crossfade type: 0 off, 1 at the fixed point `x`, 2 found automatically. Writing Mix sets `xf=1`.
- Only songs (`songtype` S) are marked.

This is the least certain format: it is known only from the source code of a converter, SAMBC2RadioDJ. The size of the column
in the real program is not known; a text that would not fit is refused, never cut off. Firebird, PostgreSQL and SQL Server
databases are not supported.

## mAirList

One XML file per track, `song.mp3.mmd`, beside the audio file:

```xml
<PlaylistItem Class="File">
  <Title>…</Title>
  <Markers>
    <Marker Type="CueIn" Position="0.000"/>
    <Marker Type="Ramp1" Position="12.300"/>
    <Marker Type="StartNext" Position="190.300"/>
  </Markers>
</PlaylistItem>
```

`FadeIn` is where the fade-in ends and `FadeOut` where the fade-out begins. Existing files keep everything AutoMarker does not
know, including comments. Tracks already in mAirListDB keep their markers until the files are read again with *Mass Edit*.

Assumed: a file with only title, artist, duration and markers, as AutoMarker creates it for tracks that have none, is enough.

Sources: mAirList manual and documentation (file tags and metadata, mAirListDB library), the mAirList community, and the
samples of the open-source program mairlist-feeder.

## PlayIt Live

**Control API** (needs the Remote Management module and an API key): `GET /api/control/tracks/listItems` lists the tracks,
`GET /api/control/tracks/{guid}` returns one with `cuePoints` in seconds, and `POST /api/control/tracks/updateTrack/{guid}`
saves it. The API has no partial update, so the whole track is sent back with only the cue points changed, and AutoMarker then
checks that nothing else changed.

**CSV**: the file made by *Manage Tracks > Export to CSV* is written again with new values in `Cue In`, `Intro` and `Cue Out`. It is
imported with *Add New Tracks > From a CSV Import File* and the option to replace tracks with the same file path.

`Cue Out` is the moment the next track begins, so it receives Mix. In the CSV, `Intro` is a length that starts at Cue In.
Assumed: in the API, `intro` is a position.

Sources: PlayIt Live Control API reference, PlayIt Live manual (CSV Track Import, Manage Tracks), release notes.

## Myriad Playout

Myriad has no documented way for other programs to write timings directly, but since version 6.8.2 it has an *Update Media* wizard
(View menu) that reads a list. AutoMarker needs a list exported from Myriad with the Media ID and the file name, and creates a
tab-separated list with `MediaId` and the columns in the table above. The ending `ms` marks a column as milliseconds.

Assumed: the names of the columns in Myriad's own export, which are not documented (AutoMarker accepts many spellings and names
the ones it found), and that empty cells leave a value as it is.

Sources: Broadcast Radio help centre (importing and updating media, column names), Myriad release notes.

## StationPlaylist

Cue points are stored in tags inside the audio files, which AutoMarker never changes. It creates a command file with one line
per track for StationPlaylist's own Track Tool:

`TrackTool.exe /f "song.mp3" /settag "Cue=500" /settag "Intro=11800" /settag "Segue=190300"`

Values are milliseconds. `Cue` and `Segue` are positions, `Intro` is a length that starts at Cue. Nothing changes until you run the
file yourself, and then it is Track Tool that changes the tags of your audio files.

Source: the help file of Track Tool.

## Reporting a problem

*Playout Software > Copy details for a bug report* contains the checks, three examples of how your program really stores cue points, the
latest writes and the latest problems. Those examples are usually enough to correct a wrong assumption.
