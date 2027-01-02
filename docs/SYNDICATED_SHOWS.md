# Syndicated shows and the RadioBOSS scheduler

These two pages appear only when the playout software is RadioBOSS. Finding episodes and making cue files works without
RadioBOSS's API. Everything that touches its schedule needs the API: RadioBOSS running, a password under *Settings > API*
in RadioBOSS, and the same password on the page *Playout Software*.

**State:** tried with RadioBOSS 7.2.5.0 on a computer that was not on the air: events were added, changed and deleted, two
events paused and resumed on the second, and a two-part show played with its cue titles, then RadioBOSS went on with its
playlist. Song matching was tested with real recordings. It has not run at a live station yet.

## Setting up a show

1. *RadioBOSS Scheduler*: select your rotation event, press **Pause during shows**, and do the same for the ads. This puts
   them into the group "Paused during shows".
2. *Syndicated Shows*: choose the folder where new episodes arrive. This is your Downloads folder unless you change it. If
   an FTP server receives them, choose the folder it writes to.
3. **Add show...**: name, words its file names contain, days, time and length.

From then on, AutoMarker looks for a new episode every minute while it is open.

## What happens with a new episode

- AutoMarker waits until the files are complete. ZIP files, several parts and one track list per part are understood. If a
  part is missing it waits, and a damaged or cut-off file is refused. The episode from last week stays in place until the
  new one is ready.
- The songs in the text file are looked up in the audio, a cue file is written beside each part and read back, and the
  playlist `<Show>\<Show>.m3u8` is pointed at the new files. RadioBOSS's event always plays this playlist, so the event
  itself never changes.
- The files that arrived are only read. AutoMarker keeps its own copy of the newest two episodes and deletes older copies.

## Where the times come from

| Shown as | Meaning |
|---|---|
| found | The recording in your library was heard at this place. Also works if the DJ plays it up to 8 % faster or slower |
| weak match | Something similar was heard, often another version of the song. Listen to it |
| text file | Not found, but the track list gives a time |
| found by AudD | AudD recognised it there. Only if you switched AudD on |
| estimated | Placed between its neighbours, where the sound changes most. With one unknown song between two that were found, half of the estimates were within 12 s in tests, one in ten was off by more than 79 s |
| estimated, "rough guess" | Three or more unknown songs in a row. **Usually wrong by minutes**, often by a whole song |
| left out | No position could be given, so it is not in the cue file |

Songs can only be found if their recordings are in your library. New releases often are not, and a show made only of those
has nothing but rough guesses, unless you use AudD.

Select a song and press **Listen** to check it, or **Change...** to correct it. Everything runs on your own computer and no
audio is sent anywhere, unless you switch on AudD.

## Songs that are not in your library: AudD

[AudD](https://audd.io) is a paid recognition service of another company. AutoMarker uses it only if you enter a key of your
own and switch it on.

- **What is sent:** only the stretches of a show where songs are missing, as a mono MP3 without names or tags. You need the
  right to send them the show. AudD's terms do not say how long uploads are kept.
- **What it costs:** one request per 12 seconds that are recognised. AutoMarker has one piece in four recognised, so an
  hour needs up to 75 requests. A song whose beginning AudD cannot tell may then be placed about 20 seconds off. In
  January 2027 AudD listed $5 a month with 1,000 requests included, and a trial with 300 requests. Look up the present
  prices before you begin.
- **Limit:** AutoMarker never uses more than 900 requests in any 31 days. Change this under **AudD key and limit**. A
  stretch that would go over the limit is not sent, and its songs are estimated. Every attempt counts, even if AudD refuses
  it. Requests from another computer or program with the same key are not known to AutoMarker.
- Answers are kept in `audd-answers` in the data folder, so the same episode is not paid for twice.
- If AudD cannot be reached or refuses, the episode is prepared anyway, with estimates, and the page shows the reason. Press
  **Prepare again** once it is solved.
- New or unreleased songs may be unknown to AudD too.

Tried with one real one-hour dance show of which no song was in the library: AudD recognised 14 of the 15 songs with 75
requests. Other shows may do better or worse.

**Cue file for a recording...** does the same for any recording, without a show.

## In RadioBOSS's schedule

For each show AutoMarker adds up to three events in the group "AutoMarker shows":

| Event | When | What |
|---|---|---|
| pause rotation | 20 s before the show | `disablegroup Paused during shows` |
| show | on time | the show's playlist |
| resume rotation | 20 s before the end | `enablegroup Paused during shows` |

The 20 seconds are there because rotation events are often set to run ten seconds early. If one show follows another, only
the last one resumes the rotation. These events run inside RadioBOSS, so AutoMarker does not have to be open for them.

If RadioBOSS was closed when a show ended, the rotation would stay off. AutoMarker notices this two minutes later and
switches it on again, but only while AutoMarker is open.

Each change is sent with every attribute the event already had, and the schedule is read back afterwards. If RadioBOSS
stored something else, or another event changed at that moment, AutoMarker says so. A copy of the schedule from before each
change is kept in `schedule-backups` in the data folder (the last 200), and **Restore...** brings back deleted and changed
events.

Events that run at certain minutes of each hour can be switched, grouped and renamed here; change their times in RadioBOSS.

## Sources

[Remote control API](https://manual.djsoft.net/radioboss/en/remote_controlapi.htm),
[scheduler commands](https://manual.djsoft.net/radioboss/en/scheduler_commands.htm). Not in the manual, but seen in
RadioBOSS 7.2.5.0: `Days` counts **from Sunday**; `TimeType` 0 is a time of day and 1 is certain minutes of chosen hours; a new
event gets an `Id` from RadioBOSS, not the one that was sent; `ItemImageIndex`, `NextRunStr`, `TimeToStart`, `IntTimeToStart`,
`WasStartedLast`, `ManualStart`, `ItemDuration` and `ItemDurationTS` are kept by RadioBOSS and may change at any time.

If a show stops after its first part, look at the button *Stop after this track* in RadioBOSS.
