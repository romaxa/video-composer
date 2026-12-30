# Configure Video Composer on macOS

Run `scripts/doctor` from the folder containing `scripts` and `src`. If it prints
`All three command-line probes passed.`, you can go straight to
[choosing a workflow](workflows.md). Local editing needs Python 3.9 or later,
OpenShot with CLI support, FFmpeg and ffprobe. All environment overrides are
optional. The scripts read the current shell environment and command arguments.
They load no `.env` file or global settings file.

## How the scripts find tools

Video Composer chooses each executable independently when a command starts.
The first applicable setting wins.

1. An explicit tool flag on a command that accepts it. For example,
   `scripts/annotate`, `scripts/soundtrack`, `scripts/finish` and `scripts/check-action` accept `--ffmpeg` and `--ffprobe`.
   The Python CLI's `compose` subcommand also accepts `--openshot`.
   Use the environment variables below for `scripts/compose`, `scripts/trip`
   and `scripts/doctor`.
2. A nonempty `VC_` override pointing to an absolute executable path.
   The scripts expand a leading `~`. A bad path stops discovery for that tool.
3. The first matching executable in an absolute directory on `PATH`.
   The search skips empty and relative entries such as `.`.
4. The app bundle path in the table.

### Environment variables

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `VC_OPENSHOT` | No | `openshot-qt` on `PATH`, then `/Applications/OpenShot Video Editor.app/Contents/MacOS/openshot-qt` | Creates the editable project and exports the film. |
| `VC_FFMPEG` | No | `ffmpeg` on `PATH`, then `/Applications/Jellyfin.app/Contents/MacOS/ffmpeg` | Processes media and checks the export. |
| `VC_FFPROBE` | No | `ffprobe` on `PATH`, then `/Applications/Jellyfin.app/Contents/MacOS/ffprobe` | Reads stream information for indexing and verification. |
| `PATH` | Inherited | Shell search path, or Python's `os.defpath` for tool discovery if unset | The launchers also use it to find `python3`. |
| `HOME` | Inherited | Current user's home directory | Sets the base for `~/Movies/video-composer/`. |

Standalone FFmpeg and ffprobe work without Jellyfin. You can see the discovery
rules in `src/video_composer/preflight.py`.

### Override a path in Terminal

To try the standard OpenShot app for a single check, prefix the command with
the setting. Quote paths containing spaces.

```sh
VC_OPENSHOT="/Applications/OpenShot Video Editor.app/Contents/MacOS/openshot-qt" scripts/doctor
```

To keep a setting for subsequent commands in this Terminal session, use
`export`. This example assumes both FFmpeg tools are already on your shell's
search path. Check that the first two commands print absolute file paths.

```sh
command -v ffmpeg
command -v ffprobe
export VC_FFMPEG="$(command -v ffmpeg)"
export VC_FFPROBE="$(command -v ffprobe)"
scripts/doctor
```

Run the film command in the same shell. A coding agent running in a different
shell may see different settings. To restore automatic discovery, run

```sh
unset VC_OPENSHOT VC_FFMPEG VC_FFPROBE
scripts/doctor
```

## Local job settings

Choose **60–300 whole seconds**. Keep the source and work folders separate.
Neither folder can contain the other.

| Command | What you supply | Defaults and saved settings |
| --- | --- | --- |
| `scripts/compose` | Source folder and seconds, followed by an optional title | Reads the top level in filename order. The source folder name supplies the default title. Each run gets a fresh folder under `~/Movies/video-composer/`. |
| `scripts/trip` | Optional `--source`, `--seconds` and `--work` | Scans recursively. Defaults to `~/Movies/video-composer/current-source`, 60 seconds and a fresh folder such as `~/Movies/video-composer/trip-001`. Supply `--source` if the default is missing. |
| `scripts/trip --resume` | Existing job folder | Reads `trip.json`, including the resolved source path, duration, selection options and review mode. Changing the source link leaves the saved job pointing to the original folder. |

Use `--index-only` to stop after building the inventory. This step needs
ffprobe. Resume with the job folder printed by the first command. Start a
fresh job to change the recipe. The scripts discover tool paths again on
each run, so you can correct a broken override before resuming.

### New general trip jobs

- `--selection quality` screens sample windows locally. Use `--selection time` for the original time sampler.
- `--selection vision` uses a [vision profile, topic and call limit](vision.md) on video only. Choose `--vision-sampling adaptive` (default), `dense` or `action`. Changing the sampling policy requires a fresh job and a new LAN approval if using a network server.
- `--group auto` picks the group with the most available footage, or the groups containing protected events. Use a number from the index or `--group all` to override it.
- `--photos off` is the default. Choose `still` or `motion` to include JPEGs.

These flags apply when starting a general trip. Outfit and external review jobs keep their own selection rules. Older recipes retain their previous settings. See [trip selection](workflows.md) for details.

## Optional JSON files

Save recipes as plain UTF-8 text outside the source folder. The two formats
use different clocks.

**Keep an event from an original recording.** Save this example as
`~/Movies/video-composer/keep.json`. Replace the sample hash with the
recording's 64-character lowercase `sha256` value from `index.json`.
The range includes second 17 and stops at second 30, exclusive.

```json
{
  "moments": [
    {
      "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
      "start_s": 17,
      "end_s": 30
    }
  ]
}
```

Pass `--keep "$HOME/Movies/video-composer/keep.json"` when creating a trip.
The job saves a copy of the ranges. They must fit within the original files
and the target duration. Use this option with outfit filtering and external
review both off. See [how to check protected moments](action-review.md).

**Make a silent viewing copy.** Save the following as
`~/Movies/video-composer/silent.json`.

```json
{"original": []}
```

Replace the source folder with your own. The example adds a silent
`finished.mp4` alongside the first cut.

```sh
scripts/compose "$HOME/Movies/trip-clips" 60 weekend \
  --finish "$HOME/Movies/video-composer/silent.json"
```

For selected camera audio, `original` takes pairs of start and end seconds
on the **exported movie**. A visual effect alone retains the camera track.
The [finishing guide](finishing.md) covers `music`, `music_db`, `transitions`,
`reactions`, `source_sha256` and applying a recipe to an existing export.

## Optional features and test settings

| Feature | Extra requirements |
| --- | --- |
| `scripts/doctor --demo` | FFmpeg with the `libx264` encoder for synthetic clips. |
| [Local outfit filtering](workflows.md#optional-outfit-filtering) | Swift, the macOS SDK and Apple Vision. Pair a local selection brief with an outfit. A composition's `--description` is a local note. |
| [Motion review](action-review.md) | OpenCV and NumPy for `scripts/check-action --motion`. |
| [Scene titles and emoji](annotations.md) | Optional Pillow and installed fonts for rendering. Generating cues requires a pinned local Ollama vision profile. |
| [Music selection](soundtrack.md) | FFmpeg, ffprobe and a local audio file or mounted music directory. The default skips this pass. |
| [Finishing helpers](finishing.md) | Swift and AppKit for reactions. The optional `scripts/suggest-ambience` helper uses `faster-whisper==1.2.1`. |

**Tests only.** `VC_NATIVE=1` enables native integration tests and
`VC_MOTION=1` enables optional motion tests. Both groups are off by default.
The [test commands](development.md#test-locally) use `PYTHONPATH=src`.
The launchers set their own import path.

## Privacy and sharing

External thumbnail review defaults to `--review-mode none`. The experimental
`codex` mode can send recognizable thumbnails and a filtered brief. It needs
the Codex CLI, a dedicated `--review-codex-home` and a matching local
`--review-approval` receipt. The review process sets its own `CODEX_HOME`
and checks macOS sandbox isolation before sending thumbnails.
Resuming an external review for export requires the home and receipt again.

An agent may send prompts, command arguments and output to its provider.
Use `--summary` on both initial and resumed trip commands to omit the full
inventory from terminal output. The job name remains visible.
Keep projects, logs, indexes, reports, thumbnails, recipes and caches private.
Watch and listen to the exact MP4 you intend to share. The editable project
and `first-film.mp4` retain available camera sound even after a silent finish.

## Troubleshooting

| Symptom | What to check |
| --- | --- |
| `path must be absolute`, `file does not exist` or `file is not executable` | Point the override at the executable inside the app bundle or installation directory. Clear stale overrides and rerun `scripts/doctor`. |
| `unexpected response` or a timeout | Open OpenShot normally once. Confirm its CLI supports `--cli intro`. FFmpeg and ffprobe must each answer `-version`. Each probe has a ten-second timeout. |
| The checks pass but the demo reports an unknown encoder | Choose an FFmpeg build with `libx264`. The regular version probe does not test encoders. |
| A new trip fails before indexing | Check that the source resolves to a readable folder and that `--work` names a new folder under a writable parent. For an existing job, use `--resume`. |
