# Select clips by outfit

To make a one-minute film featuring someone in a blue jacket, replace `$HOME/Movies/trip-clips` with your source folder. Choose a short label for the person and describe their clothing. Quote descriptions that contain spaces. Outfit matching uses Apple Vision and requires Swift and the macOS SDK.

```sh
scripts/compose "$HOME/Movies/trip-clips" 60 ski-day \
  --outfit 'A=blue jacket' --analysis-brief 'only A'
```

The command creates a new folder, adding a number if the name is taken. Use the opening commands it prints. On the first run with this name, you can use these commands.

```sh
open ~/Movies/video-composer/ski-day/first-film.mp4
open -na "OpenShot Video Editor" --args ~/Movies/video-composer/ski-day/first-film.osp
open ~/Movies/video-composer/ski-day
```

By default, images stay on your computer. Without outfit filters or external review, `scripts/compose` takes clips in filename order until it reaches the requested duration. A brief alone does not enable event recognition. Use `--description` to save a private note locally.

## Describe people and clothing

- `--outfit 'A=blue jacket'` sets the outfit for the entire trip. Add `--outfit 'B=red jacket'` for another person.
- `--outfit-day '2000-01-02:A=green jacket'` overrides the outfit for a date in the video metadata. If the date is missing, use the exact source filename in place of the date.
- `--outfit-sample "A=$HOME/Movies/video-composer/ref.jpg:0.1,0.2,0.3,0.4"` marks a person in a reference image. The four numbers give the left edge, top edge, width and height of the box as fractions of the frame, measured from the upper left.
- `--analysis-brief 'only A'` requires a likely match for A. Use `more A` to prefer those clips or `A and B together` to require two distinct people in view at the same time. The brief accepts English and Russian.

The detector checks three consecutive frames every two seconds. It can miss brief appearances and can only estimate when someone enters or leaves between samples. Similar clothing or people crossing paths can cause mistakes. Uncertain matches get the label `participant_unknown`. The thresholds are experimental. Clothing alone cannot establish identity.

### Exclude reference frames

To exclude the reference frame from analysis, put a file named `ref.jpg.json` next to `ref.jpg`. **External review requires this file for each reference image.** Use the absolute path of an actual video in the source catalog. Count frames from zero on a 30 fps timeline.

```json
{"schema_version":1,"source_path":"/absolute/trip/clip.mp4","source_frame":300,"adjacent_frames":[298,302]}
```

The tool excludes each listed frame plus one frame on either side. During local processing, temporary JPEGs can reach disk before filtering, but Apple Vision only analyzes the remaining frames. For external review, the tool applies exclusions before creating thumbnails to send.

## Check the result

- `appearance-list.json` lists likely appearances and uncertain matches. An empty scene number means the cut omitted that appearance.
- `selection-trace.json` records the reason for each choice, the full source path and the frame range. The end frame is exclusive.
- `cut-list.json` maps scenes to source files.
- `report.json` records the project and movie verification results.

If the available footage falls short, `job.json` reports `insufficient_allowed_material` and the number of missing frames. The status `no_matches` means no scene passed the filters. In both cases the cut stops without repeating footage.

## External review

External review is off by default. This preview has not been tested for live thumbnail delivery or the quality of a live model's responses. Enabling `--review-mode codex` requires separate approval covering the account settings, CLI version and isolation profile. A rejection or failure produces `review_failed`.

Review sends freshly generated JPEGs, relative times and a brief filtered to a limited vocabulary. Use neutral labels such as A and B. A label that doubles as a topic word, such as `family`, can appear in the filtered brief. **People and places may still be recognizable in the thumbnails.**

The local `review-audit` folder records the filtered brief, thumbnail manifest and review settings. It does not retain the JPEGs. A normal cut runs no second pass for comparison. The paired test on synthetic data produces `quality-report.json`.

Run the following checks without personal recordings or live model requests. The second command uses the installed OpenShot and FFmpeg tools.

```sh
PYTHONPATH=src python3 -B -m unittest tests.test_phase2_cli -v
VC_NATIVE=1 PYTHONPATH=src python3 -B -m unittest tests.test_phase2_native -v
```
