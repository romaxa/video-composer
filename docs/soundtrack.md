# Compare music against a film

Use a music file you can use with the film, or point to a folder on your machine or a mounted drive. Selection and mixing run locally with Python, FFmpeg and ffprobe. There is no online catalog lookup, model request, file upload or credential configuration. The default workflows make no music choices until you supply `--music`.

## Compare three choices

```sh
media="$HOME/Movies/video-composer"
movie="$media/weekend/first-film.mp4"
work="$media/listen"
scripts/soundtrack "$movie" --work "$work" --music auto \
  --music-library "$HOME/Music" --music-theme calm --music-preview 3 \
  --music-cache "$media/audio-cache"
open "$work/index.html"
```

Use a fresh work folder outside the library. Keep the cache separate from the work folder. The page plays the same opening picture for every choice, up to 24 seconds at up to 1280 × 720. Switching tracks keeps your playback position and volume. Each candidate has its own MP4. Preview audio fades out at the end of the excerpt. A long introduction can hide the first vocal line. For a different starting point, prepare a trimmed copy of your recording and use it as the single track.

After listening, choose a number shown on the page. Keep the movie, music folder and comparison files in place.

```sh
scripts/soundtrack --work "$work" --select 2
open "$work/scored-02.mp4"
```

The command checks the input movie, selected preview and audio file against their saved SHA-256 values, then creates a new full-length mix. It stream-copies video, including the original frame rate and any previously rendered titles, and produces stereo AAC. You can also export another number. Existing copies are preserved. Use the work folder on the same computer where it was created.

## Use a specific track

```sh
scripts/soundtrack "$movie" --music "$HOME/Music/score.m4a" --work "$media/custom"
```

This produces `scored-01.mp4`. With a single file, `--music-preview 1` lets you audition it first. Use a constant-rate 30 fps or 30000/1001 fps MP4 with a known frame count and a first picture at the start of the movie. The mix uses only the selected soundtrack. To keep approved portions of camera sound or to set a precise gain, use [a finishing recipe](finishing.md) instead.

## During a new edit or trip resume

```sh
scripts/compose "$media/clips" 90 outing --music auto --music-library "$HOME/Music"
scripts/trip --resume "$media/holiday" --music auto --music-library "$HOME/Music" \
  --music-theme energetic --summary
```

Compose writes a `soundtrack` folder beside the movie. Trip uses a new `soundtrack-001` folder beside the current verified movie, incrementing the number on subsequent requests. When annotations are requested, the music pass uses the annotated copy. A regular resume never scans a music folder. For a movie that already uses `--finish`, run the standalone command on the exact copy you want to score. It replaces all its audio.

## How selection works

- `--music auto` requires `--music-library DIR`. A network share must already be mounted as a directory or locally staged. An SSH address, streaming URL or service token is not a folder. The library stays read-only. Nested folders are included, hidden entries and symlinks are skipped.
- MP3, M4A, AAC, WAV, AIFF, FLAC, OGG and Opus files are candidates. The local FFmpeg build must be able to decode the audio. The default `--music-limit 120` examines a deterministic sample by relative path. Use 0 to examine the entire library. Unreadable and silent candidates are skipped.
- `--music-cache DIR` saves measurements and track metadata outside the library. A change in file identity, size or modification time causes a fresh analysis. The cache and `choices.json` are private. Keep them and all media paths outside the release.
- Choose `calm`, `cinematic`, `playful`, `energetic` or `balanced`. The default `auto` counts recognized topic emoji in matching local annotations. For an existing annotated copy, keep the JSON printed by `scripts/annotate` as `result.json` beside it. A verified report records the topics from the plan used for that copy. For older reports, keep the referenced plan in place. Without matching cues the default is `balanced`. Music selection alone never sends frames to a model.
- Library previews check the beginning of each selected recording as well as the interior sample. If the opening cannot be decoded, the next ranked recording can take its place. A request for a specific file fails if that recording cannot be used.
- A sample of up to 24 seconds from inside each recording supplies tempo, energy, brightness, level and dynamics estimates. The score combines these features with genre and film duration. Different artists get priority. Pulse estimates can be half or double the perceived tempo. `--music-instrumental` requires an explicit instrumental tag or recognized title marker. It does not detect vocals by ear.
- The default library mode offers up to three distinct choices. `--music-preview 1` through `6` changes the count. `--music-preview 0` renders the top result directly. Gain is adjusted from the measured sample. The [finishing rules](finishing.md) handle trimming, repetition and small tempo changes. Cuts stay in place.

Review the chosen recording, mixing level and permissions before publishing a video. Music metadata and filenames alone cannot establish permission to share the result.
