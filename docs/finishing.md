# Music, camera sound and reactions

Finishing accepts 30 fps MP4s and audio-only changes on constant 30000/1001 fps movies. It produces a new
viewing copy. You can change the choices and rerun it after editing.
The original movie and the OpenShot project keep their original sound.
Keep these private if the audio includes anything you want to leave out.

For optional content-based titles and emoji on a 30 or 29.97 fps video, see [scene annotations](annotations.md). This separate pass can also use an existing finished movie.

[Compare tracks from a local library](soundtrack.md) to audition several options. A finishing recipe accepts one soundtrack. The optional `music_sha256` field locks it to the selected file. Dissolves, reactions and scene leveling still use the 30 fps project clock.

## Use it during creation

Save the following as `finish.json` beside a local soundtrack you can use.
The music file is resolved relative to the recipe.

```json
{"music":"score.wav"}
```

```sh
scripts/compose ~/Movies/trip-clips 90 family-ski --finish finish.json
```

Use the printed path to `finished.mp4`. The normal project, `first-film.mp4`
and its verification report remain available for editing. Without
`--finish` the regular command produces only its usual files.

## Smooth changes in camera sound

Use this recipe for a separate copy with the full camera track. Keep the matching `cut-list.json` beside the source MP4.

```json
{"level_audio":true}
```

The tool measures the louder channel of each approved shot segment, aims for −24 dBFS RMS and fades the first and last 50 milliseconds at each cut. Gain is limited to −12 through +9 dB. Levels below −55 dBFS stay unchanged. This reduces sudden jumps while preserving quiet passages. It cannot identify unwanted speech.

With `original` ranges, the tool measures and levels only the selected portions. An empty list stays silent. A music recipe still excludes camera audio unless you explicitly include ranges.

## Apply it to an existing movie

```sh
scripts/finish ~/Movies/video-composer/family-ski/first-film.mp4 \
  --recipe finish.json --output ~/Movies/video-composer/family-ski/viewing-copy.mp4
```

The output path must be new. Before rendering, the tool checks that the
destination supports hard links so it can publish the movie without overwriting
another file. If this check fails on an external drive, choose a folder on
your Mac and copy the finished MP4 to the drive afterward.

Times are seconds on the final movie clock. If the camera audio starts late, the mix fills the leading gap with silence before applying the approved sound windows. A mix requires the first picture at the start of the movie. If the video track starts late, export an aligned copy first and review the windows again.
This example assumes a 90-second movie. Replace all times with cues from
your own cut and check the result before sharing.

```json
{
  "music": "score.wav",
  "music_db": -3,
  "original": [[12.2, 14.7], [63, 66.3]],
  "transitions": [20, 52.5],
  "reactions": [
    {"at": 30.3, "activity": "snowfall", "corner": "top-left"},
    {"at": 64.3, "activity": "recovery", "corner": "top-right"}
  ]
}
```

- **Music** replaces all camera sound by default. A track within 10% of
  the film duration changes tempo to fit. Shorter tracks loop and longer
  ones trim. The music fades out at the end. Set `music_db` to adjust its
  gain in decibels.
- **Original sound** returns only in the listed intervals. Music drops by
  about 11 dB while each interval plays. Short fades stay inside its
  boundaries. Times must be ordered, non-overlapping and inside the film.
  With no music, an empty `original` list gives silence. With only visual
  effects and no `original` key the full camera track is copied.
- **Transitions** hold the last outgoing frame and dissolve it into the
  incoming motion over ten frames. Use only at selected cut times. The
  frame count stays the same.
- **Reactions** pop into a corner for 1.5 seconds. Supported activities are
  `landing`, `snowfall`, `recovery`, `summit`, `sunshine`, `celebration`
  and `sparkles`. Choose `top-left`, `top-right`, `bottom-left` or
  `bottom-right`. Check that the corner stays clear. This option uses
  Swift, AppKit and Apple Color Emoji on macOS.

Set `"reactions": "auto"` to use the neighboring `shots.csv` or, if absent,
the source filenames in `cut-list.json`. The rule matches the exact labels
“over the box”, “snowfall”, “back on skis”, “summit”, “at the summit”
and “sunshine”, ignoring case and treating hyphens and underscores as
spaces. It leaves at least 20 seconds between reactions and skips unknown
labels. Unlabeled camera files need explicit cues. There is no automatic
visual recognition of a fall, recovery or facial expression.

## Find quieter moments locally

For music with no risk of including camera speech, leave `original` out.
To restore a cheer, laughter or sound from a run, listen to the specific
interval first. The optional helper below uses the bundled Silero voice
detector and signal levels. It only suggests intervals and doesn't change
the film. It neither recognizes sentiment nor reliably rules out shouting.

```sh
uv run --no-project --with faster-whisper==1.2.1 python scripts/suggest-ambience \
  ~/Movies/video-composer/family-ski/first-film.mp4
```

Installing packages requires a download. Analysis runs on the Mac without
uploading the recording or making a transcript. Copy only reviewed
`candidates` into `original`. Copy the returned `source_sha256` field to
the recipe to reject a different source movie. Recheck the intervals
whenever the edit changes. For a reusable music-only recipe, omit both
the hash and the intervals.
