# Video Composer architecture

Video Composer is a local Python command-line pipeline. Given a folder of videos and a target duration, it selects frame ranges, builds an editable OpenShot project and exports an MP4. The project links to the original files, so keep them in place. Both entry points share the same timeline and verification code.

```text
scripts/compose -> cli.py ----------------+
                                          v
scripts/trip -> trip.py -> TripCache -> pipeline.compose
                                          |
                                       CutList
                                          |
                                      OpenShotCLI
                                          |
                               saved project + movie
                                          |
                                       verify.py
                                          |
                                      report.json
```

## From source files to a verified export

| Step | Where to look | What happens |
| --- | --- | --- |
| Choose inputs | `src/video_composer/cli.py` and `src/video_composer/trip.py` | Both build a `ComposeRequest`. By default, `scripts/compose` reads top-level clips in filename order until it has enough footage. `scripts/trip` saves the resolved source and settings in `trip.json` and locks the job during processing. |
| Index an archive | `src/video_composer/archive.py` | `TripCache.index` walks subfolders, reuses valid probe results, skips exact duplicates by SHA-256 and records skipped files in `index.json`. `trip_media.py` splits date groups and prepares optional JPEGs. `quality.py` compares nearby candidates inside disjoint time ranges and caches numeric scores. Reserved intervals remain intact. |
| Plan the cut | `src/video_composer/pipeline.py` and `src/video_composer/model.py` | `compose` records the selected sources and writes `cut-list.json` and `selection-trace.json`. Each `Scene` maps a source range to an equally long timeline range. `validate_cut_list` requires a contiguous timeline from frame zero to the exact target at 30 fps and rejects overlapping ranges from the same source. |
| Render | `src/video_composer/openshot_cli.py` | `OpenShotCLI.create_project` saves `first-film.osp`. `reopen_and_export` opens it in a fresh session, exports `first-film.mp4` and reads back the timeline. |
| Verify | `src/video_composer/verify.py` | `verify_project` compares source paths, trims and timeline positions against the `CutList`. `verify_movie` uses ffprobe and FFmpeg to check decoded frame count, stereo audio, expected silence and channel levels. The pipeline rechecks selected source hashes before writing the verified `report.json`. |

## How resume chooses an export

Run `scripts/trip --resume` with the **job directory** containing `trip.json`. The job's `run-report.json` tracks the latest run, including interruptions and indexing. A separate `verified-export.json` records the last verified attempt and the input and catalog digests. An index-only run can update progress without losing that checkpoint.

1. `trip.execute` reloads the recipe and refreshes the index. If the digests match the checkpoint, it reads the saved attempt's `report.json`.
2. `verify_freshness` checks the verified status, paths, hashes and timestamps of both outputs. The job also checks the reported frame count against the target. A manual save that changes the project stops reuse and leaves the edit intact.
3. `latest_version` looks for completed edit reports in this attempt. It verifies the newest saved pair before returning its actual duration and paths. The original checkpoint remains separate.
4. With changed inputs or no previous verified export, a new render gets a fresh directory such as `attempt-002`. The job updates the checkpoint only after verification succeeds. For a partial export, check the attempt's `job.json` for the failed stage.

## Revisions and finishing

- **Change the timeline.** `scripts/edit-film inspect` reads the saved project and returns its SHA-256 revision. `src/video_composer/edits.py` checks that revision before applying edits to a contiguous, single-track timeline. For inserts and replacements, use `scripts/edit-film find` with the trip index and check the match. A successful edit writes `film.osp`, `film.mp4`, `changes.json` and a new verification report in a separate directory such as `edit-001`. See [Trip jobs](trip-jobs.md).
- **Make a viewing copy.** `scripts/finish` calls `src/video_composer/finish.py` to apply a JSON recipe with FFmpeg. It checks frame count and, for a new mix, audio duration before publishing a separate MP4. The project and original export stay intact. See [Finishing](finishing.md).

## Privacy

Optional [visual selection](vision.md) runs through `scripts/trip`. The sampler builds the permitted schedule. The provider validates batches, the cache checks content and model identity, and the selector enforces source intervals before assembly. Added action context is recorded separately from the model observations. Only `scripts/check-vision` reads the evaluation labels.

Keep job directories local. Reports can contain source paths and filenames. Use `scripts/trip --summary` to limit terminal output when an agent runs the command. External thumbnail review is off by default. With explicit approval, a dedicated review home and a matching receipt, `src/video_composer/review.py` stages JPEGs with opaque IDs, relative times and a restricted brief for Codex review. The images can still identify people.

## Repository layout

`scripts/` contains command wrappers. `src/video_composer/` holds the reusable Python modules and Swift helpers. `tests/` covers the pipeline and native tools, including resume cases in `tests/test_trip.py`. `docs/` contains workflow guides and `reference/` records design influences. The release packager uses `release-files.txt` to select files for the ZIP.
