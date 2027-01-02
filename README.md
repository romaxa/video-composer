# Video Composer

Give your coding agent a folder of phone and GoPro videos and optional JPEG photos. Get a **one-to-five-minute MP4 and an editable [OpenShot](https://www.openshot.org/download/) project** on your Mac.

I built this because I kept coming home with tens or even hundreds of gigabytes of footage and putting off the edit. I wanted to ask for a first cut, watch it, and take over in OpenShot whenever a moment needed a little more time.

## Try it with your agent

After [setup](#set-up), open the extracted folder in a terminal agent that can read files and run shell commands. I tested this workflow with OpenAI Codex. For a first test, paste this prompt.

> Read AGENTS.md. Run the synthetic demo without accessing my videos. Check that the export succeeded and give me the commands to open the movie and the OpenShot project.

Then try your own footage. Replace the example path with a folder you want the agent to use.

> Read AGENTS.md. Make a 90-second rough cut from ~/Movies/trip-clips, including subfolders. Use the local trip workflow and summary output. Keep my originals intact, leave external thumbnail review off, and give me the verified MP4 and editable project.

The [agent guide](docs/agent-guide.md) is also included as `AGENTS.md` in the release ZIP. The media pipeline runs locally without a hosted service. Your agent may still send prompts and terminal output to its model provider. You can also run the commands directly without an AI account or additional Python packages.

## Choose a workflow

**0.1.0-rc.8** is a command-line preview. This release adds [recovery for interrupted trip jobs](docs/trip-jobs.md#find-the-stopping-point), checks more of the exported picture and sound, and supports preview extraction with FFmpeg 9.1.

Choose a starting point based on your collection.

| What you have | Start here | How it chooses footage |
| --- | --- | --- |
| A folder of clips you already chose | `scripts/compose` | Reads the top level in filename order until the film is full. |
| A trip across multiple folders | `scripts/trip` | Groups recordings by date, skips exact duplicates and screens potential shots locally. Saves progress for a later run. |

Both produce a 1280 × 720 movie at 30 fps with stereo audio. The project links to the original videos, so keep them in place. The automatic cut accepts MP4, MOV, MKV, M4V and AVI files. Copy camera or phone files onto the Mac first. For JPEGs, add `--photos still` or `--photos motion` to a new trip. Keep the generated `photos/` folder beside the project. Clock synchronization and reliable fall detection remain outside this preview.

## Set up

macOS is the primary platform. Some trip, annotation and soundtrack workflows have also been tested on Ubuntu under WSL. The `open` examples, macOS app paths and Swift helpers are specific to macOS. Set the [tool paths](docs/CONFIGURATION.md) for your environment.

1. Extract the full source ZIP. In Terminal, change to the extracted folder containing `scripts`, `src` and this README. Run all examples from there.
2. Install Python 3.9 or later, the OpenShot Video Editor desktop app with its command-line interface, and FFmpeg including ffprobe. OpenShot 4.3.0 was tested. The optional demo uses FFmpeg's libx264 encoder.
3. Run the checks below. The last command creates three synthetic clips and exports a one-minute test film. It does not open your media library.

```sh
python3 --version
scripts/doctor
scripts/doctor --demo
```

If you already use Homebrew, `brew install ffmpeg` installs the media tools. The scripts search absolute directories on `PATH` and then the standard OpenShot and Jellyfin app locations. A standalone FFmpeg installation works. You can override individual paths in the current shell.

```sh
export VC_OPENSHOT="/Applications/OpenShot Video Editor.app/Contents/MacOS/openshot-qt"
export VC_FFMPEG="$(command -v ffmpeg)"
export VC_FFPROBE="$(command -v ffprobe)"
scripts/doctor
```

Use absolute paths to the executables. If an override is incorrect, run `unset VC_OPENSHOT VC_FFMPEG VC_FFPROBE` to restore discovery. On macOS, allow the app to open normally before testing its CLI. If the scripts lost their executable bits during extraction, run `chmod +x scripts/*`.

## Make a film

Replace the example source with your own folder. Choose 60–300 whole seconds and provide at least that much usable video. Keep the input separate from the output directory under `~/Movies/video-composer/`.

```sh
scripts/compose "$HOME/Movies/trip-clips" 60 weekend
```

Use the two commands printed after verification. For the first run they look like this.

```sh
open ~/Movies/video-composer/weekend/first-film.mp4
open -na "OpenShot Video Editor" --args ~/Movies/video-composer/weekend/first-film.osp
```

A title like `Weekend Away` becomes `weekend-away`. Repeating the command creates a separate folder such as `weekend-away-02`. Existing source filenames stay unchanged. In OpenShot, save any changes and export again to update the movie. The previous verification report describes the original export.

For a larger archive, choose a fresh job folder and index once. To find duplicates, the indexer reads each supported video in full after it passes the `ffprobe` check. The job’s `index.json` lists skipped files and explains why each was skipped. The second command builds a 90-second cut from the saved job.

```sh
job="$HOME/Movies/video-composer/weekend-job"
scripts/trip --source "$HOME/Movies/trip-clips" --work "$job" --seconds 90 --index-only
scripts/trip --resume "$job"
```

If the archive spans multiple trips, inspect the groups in the index. A gap of more than seven days starts a new group. Missing dates form their own group. The default picks the longest group. If you protect moments with `--keep`, it selects only the groups containing those moments. For a specific group, start a fresh job with `--group 2`, for example. Use `--group all` to combine them. The original camera dates stay unchanged.

The local planner checks for unusually dark, frozen, blurry or shaky footage. It can still miss a bad shot or flag an intentional one. These checks cannot identify the funniest moment or recognize a person. Use `--selection time` to skip screening.

For a single uninterrupted run, omit `--index-only` from the first command. The output goes in an `attempt-001` folder. After an interruption, check the [recovery instructions](docs/trip-jobs.md#recover-an-export-and-open-the-latest-cut) before retrying. If OpenShot might still be writing, check the original session first. Read [the workflow guide](docs/workflows.md) for selection, editing, recovery and common failures.

## Improve the edit

- **Add titles and emoji.** [Review scene suggestions or render a saved plan](docs/annotations.md) with the optional local annotation pass. The clean movie remains available.
- **Try a theme with a local model.** [Set up optional visual selection](docs/vision.md) for video clips. For fast movement, try `--vision-sampling action` on a short folder first. It examines more frames and makes room for the approach and recovery around supported actions. The default `quality` workflow needs no model.
- **Keep a whole event.** [Protect a source interval or review motion around a cut](docs/action-review.md). Movement is a cue for a person to review. It cannot tell whether a moment was funny.
- **Compare soundtracks.** [Audition music from a local folder](docs/soundtrack.md) on the same movie excerpt, then render a selected full-length mix.
- **Choose what people hear.** [Create a separate viewing copy](docs/finishing.md) with optional audio leveling, a local soundtrack, silence, selected camera sound, dissolves or reactions.
- **Find a particular outfit.** Try the experimental [local clothing filter](docs/workflows.md). It relies on visible colors and can miss a person behind trees or in a crowd.

**Before sharing**, watch and listen to the exact MP4 you intend to send. The first movie retains available camera audio. Projects, logs, indexes, reports and caches can reveal file paths and other private information. Keep the work folder private. External thumbnail review is experimental, disabled by default and unnecessary for these examples.

## Project information

See the [configuration guide](docs/CONFIGURATION.md) for tool paths, optional features and job settings. To work on the code, start with the [architecture guide](docs/ARCHITECTURE.md) and [contributing guidelines](CONTRIBUTING.md).

The [research and credits guide](reference/README.md) links to the open-source projects, editing skills and model research we studied before building Video Composer. It covers how to keep a whole event in a cut, find moments across long recordings and preserve an editable timeline.

The guides to [trip jobs and revisions](docs/trip-jobs.md) and [local selection](docs/local-selection.md) include step-by-step examples. The documentation and command-line messages are in English. You can still use Russian for project notes, supported selection requests, outfit descriptions and [vision topics](docs/vision.md).

See the [release notes](CHANGELOG.md), [roadmap](ROADMAP.md) and [developer and testing notes](docs/development.md).

## License

Video Composer is released under the [MIT License](LICENSE). OpenShot, FFmpeg and other separately installed tools have their own licenses.
