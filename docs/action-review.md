# Keep the whole action

For a new local trip, mark the setup, movement and exit on the **original video clock**. Leave room for the skier to come back into view. A music cue can move after these boundaries are set.

## Reserve confirmed moments

Save a private `keep.json` outside the repository. Copy the original video's
`sha256` value from the trip's `index.json`, or run `shasum -a 256` on that video.
The following example uses a placeholder hash.

```json
{
  "moments": [
    {"sha256": "replace-with-the-original-video-sha256", "start_s": 17, "end_s": 30}
  ]
}
```

Run the commands from the package root to create a fresh job. Replace `$HOME/Movies/trip-clips` with the folder containing the recording. The example assumes you saved `keep.json` in `~/Movies/video-composer/`.

```sh
media=~/Movies/video-composer
scripts/trip --source "$HOME/Movies/trip-clips" --seconds 60 --keep "$media/keep.json"
```

The planner reserves the marked intervals at normal speed. It rounds boundaries outwards to 30 fps, merges overlaps and spreads the remaining time over unused footage. End times are exclusive. Missing or changed originals, invalid ranges and moments exceeding the total duration fail explicitly. The recipe stores a copy of the marks for `--resume`. Use a fresh job to change them. This option applies to general local trips. Outfit filters and external review use independent selection rules and cannot be combined with `--keep`.

## Check an existing cut

Use the actual path printed for the trip. The tool reads native cut lists and the short montage format with explicit per-angle hashes and source trims. It does not change the project.

```sh
cut=~/Movies/video-composer/trip-001/attempt-001/cut-list.json
scripts/check-action "$cut" --keep "$media/keep.json"
scripts/check-action "$cut" --motion
```

- `--keep` compares declared source ranges and hashes in the plan. Each moment needs a continuous, normal-speed take. A missing, partial or retimed moment returns exit code 2. Invalid input or a processing error returns 1. This check alone does not open the original files, inspect crops or verify a later manual OpenShot edit.
- `--motion` suggests source times under `review_s`. Review the full frame at these times, including the seconds before a recovery. The extra context may overlap a selected trim. The optional scan requires FFmpeg, ffprobe and OpenCV with NumPy. If Python cannot find OpenCV and `uv` is installed, the launcher tries to load `opencv-python-headless` from the local `uv` cache offline. The scan reads video locally without camera audio. The numeric cache under `~/Movies/video-composer/action-cache` can be reused across edits. Keep reports and hashes private.
- You can use both flags together. The movement check runs independently of the confirmed times. A suggested range has no effect on the cut or exit status.

For videos used by the edit, the scan considers the full take up to 60 seconds long and up to 30 seconds on either side of longer takes' trim boundaries. Overlapping neighborhoods share a scan. A window needs at least four unused seconds. The check samples the uncropped view six times per second, estimates camera motion and looks for clusters of features moving against the background. It returns up to two bursts per scanned neighborhood with context. Camera handling, parallax and ordinary turns can still trigger suggestions. Very brief events, low contrast, fast camera moves, activity far from the trim and entirely unused videos can be missed. Continue checking other angles and GoPro sensor cues for jumps.
