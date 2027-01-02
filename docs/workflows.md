# Working with your own videos

Start with a small copy of representative clips. Include a portrait video, a landscape video and one with speech. Use local files that are fully downloaded. Choose a source folder outside the destination tree so previous exports never become input by accident.

## Pick the right command

| Task | Command | Expected result |
| --- | --- | --- |
| Validate the three CLI tools | `scripts/doctor` | Paths and a result for the tool probes |
| Test without using a camera | `scripts/doctor --demo` | Three generated patterns and a verified one-minute export |
| Assemble clips in filename order | `scripts/compose "$HOME/Movies/clips" 60 short-film` | New versioned folder under `~/Movies/video-composer` |
| Scan folders recursively | `scripts/trip --source "$HOME/Movies/clips" --seconds 90 --index-only` | Index, run report and a resume command |
| Review unused footage | `scripts/check-action "$cut" --motion` | Suggested original time ranges in seconds |
| Apply a finishing recipe | `scripts/finish "$movie" --recipe finish.json --output "$copy"` | New viewing copy with a separate audio or visual treatment |

Replace variables in the last two commands with actual paths. Use `--help` on any script. Examples assume a macOS Terminal shell.

### A small folder

Choose clips yourself and name them in playback order, or arrange copies in a separate folder. Keep the originals intact. The simple composer stops once it has enough video. It skips symbolic links and counts repeated hard links and byte-identical copies only once. Use the trip workflow to include subfolders.

### A large or nested trip

```sh
job="$HOME/Movies/video-composer/my-trip"
scripts/trip --source "$HOME/Movies/clips" --seconds 120 --work "$job" --index-only
open "$job/index.json"
scripts/trip --resume "$job"
open "$job/run-report.json"
```

Use a new `--work` folder. Omit it to let the tool pick one. If you have already set up a `~/Movies/video-composer/current-source` link you can omit `--source`. The job saves the resolved path. It ignores symlinks inside the archive, hidden items and unsupported files. Inspect skipped entries and duplicate reasons in `index.json`.

**Date groups.** New general trips split dates at gaps longer than seven days and keep undated files in a separate group. The automatic choice favors the longest duration. A protected event selects its group, including multiple groups if required. If a single group falls short, choose `--group all` on a new job to mix groups. A year-long gap triggers `check_clock`. Check the camera dates locally before interpreting these groups as real trips. No timestamps are rewritten. The summary reports group numbers, counts and available frames without filenames.

**Pictures.** Add `--photos still` or `--photos motion` when starting a job to include .jpg and .jpeg files. For example, use the group number from your own index in place of 2.

```sh
scripts/trip --source "$HOME/Movies/trip-clips" --seconds 60 --group 2 --photos motion --summary
```

JPEGs contribute up to three seconds each. By default the planner includes about one per twenty seconds and uses more to cover a shortage of video. Photos are spread across the selected collection and placed at shot boundaries by day when possible. Motion adds a gentle zoom with a slight pan. Keep `photos/` with the project. Each photo appears as a separate silent video clip. The private `photos.json` links those clips back to the original JPEGs.

**Shot selection.** The general planner starts near the centers of roughly ten-second selections distributed over the footage. When there is room, it samples 64 × 36 grayscale frames at six fps. It checks up to two alternatives for a dark, frozen, low-detail, shaky or fragmented selection. A clean uninterrupted selection needs no further search. `screening.json` records scores, choices and locked ranges. If every candidate has issues, the best available one keeps the film at its requested length. Inspect `flagged_windows` and the exported movie. `report.json` lists dark and still intervals from a full decode. Intentional fades and photo holds can trigger these warnings.

Use `--selection time` for time sampling alone. For an important scene, supply [confirmed source ranges](action-review.md) using `--keep` when creating the job. A 60-second target with a 13-second reservation still lasts 60 seconds.

**Recovery.** Use the printed resume command on the same Mac. It reads the original recipe, checks the inventory and reuses valid cached analysis. Failed or interrupted exports stay in their own attempt folders. If an export reports an unknown state, check OpenShot for an active job before trying again.

After a successful export, `verified-export.json` points to the last verified attempt. The latest operation goes in `run-report.json`. You can run `scripts/trip --resume "$job" --index-only` to refresh the inventory without losing the saved export. Resume checks both the project and movie before reusing them. When there are verified scripted edits, the newest completed edit becomes the delivery pair. A summary with `"edit":"edit-002"` points to `attempt-001/edit-002/film.mp4` and `film.osp` for attempt 001. A shortened edit can have a different duration. The full report retains the original paths. Incomplete edits are ignored. If the inputs match but you changed either output, resume stops. Keep manual edits and start a separate job for a new automatic cut.

**Working with an agent.** Add `--summary` on both the initial and resume commands for compact JSON with job name, counts, and the verified attempt and frame count when available. This mode omits the source inventory and the usual full-path opening commands. The local job retains the details. Your agent can still see your prompt, the command arguments, the job name and any files it reads. Omit `--work` for a neutral name such as `trip-001`. See the [agent guide](agent-guide.md).

### Optional outfit filtering

Apple Vision support requires Swift and the macOS SDK. Check with `xcrun --find swiftc`. The local helper compares visible clothing. It cannot establish identity.

```sh
scripts/compose "$HOME/Movies/clips" 60 blue-jacket \
  --outfit 'A=blue jacket' --analysis-brief 'only A'
```

A strict filter can leave fewer usable seconds than requested. Inspect `appearance-list.json` for unknown matches. There is no automatic fallback to unrelated footage. A plain description is a local note. It does not turn the default composer into a natural-language search engine.

## Edit a saved project

Open the printed `.osp` path in OpenShot, save your work and close the project before applying scripted edits. The example shortens the second scene to five seconds. First confirm that it is longer than five seconds.

```sh
project="$job/attempt-001/first-film.osp"
snapshot=$(scripts/edit-film inspect "$project") && printf '%s\n' "$snapshot"
```

Check the numbered scenes locally. The output can contain private paths and labels. Continue only if scene 2 is the intended clip and lasts more than 150 frames. Keep the same terminal session. If you save the project again, start over with a new inspection.

```sh
revision=$(printf '%s\n' "$snapshot" | python3 -c 'import json,sys; print(json.load(sys.stdin)["revision"])') &&
  scripts/edit-film shorten "$project" --scene 2 --frames 150 --revision "$revision"
```

Use the actual verified attempt and its latest revision. Scene numbers begin at 1. One second equals 30 frames. `remove` closes the gap. `insert` adds after a scene, or at the beginning with scene 0. `insert` and `replace` also take `--index` and `--query`. Preview results with `scripts/edit-film find --index "$job/index.json" --query mountain`. The search uses indexed paths and available tags. It will not infer an unseen mountain from an unlabeled recording.

Each successful change creates a separate `edit-001`, `edit-002` or later folder with `film.osp`, `film.mp4`, `changes.json` and a verification report. Keep using the most recent saved project for later changes. Use OpenShot directly for multiple active tracks, transitions, gaps, time remapping or overlapping clips.

**Editing limits.** Keep the project closed while a script is editing it. Use only the index from the same trip. Keyword search can match several recordings and the editor selects the first unused interval that fits. It cannot guarantee a particular take or enforce the original trip's protected moments and exclusions. Use OpenShot directly for ambiguous matches or constrained edits. Save manual changes to a separate copy if you need to resume the original verified job later.

## Review and share

| File | What to do with it |
| --- | --- |
| `first-film.mp4` | Watch and listen. Available camera audio is included. |
| `first-film.osp` and assets | Keep with the source recordings. Moving the recordings can break links. |
| `job.json`, `cut-list.json`, `report.json` | Check status, source times and verification evidence. Keep these private. |
| `finished.mp4` | Watch the separate [finishing pass](finishing.md) before sharing. Visual effects alone can leave the original sound intact. |

To make a silent copy without changing your project, save `{"original":[]}` in `silent.json`. Choose a new output path each time.

```sh
movie="$job/attempt-001/first-film.mp4"
scripts/finish "$movie" --recipe silent.json --output "$job/silent.mp4"
```

Keep indexes, thumbnails, file hashes, recipes, reports, caches and terminal output local. An MP4 can itself reveal people, locations or speech. The optional external review route would send recognizable thumbnails and a filtered brief. It is off by default, requires a separate approval receipt and dedicated configuration, and has not been tested with a live provider for this preview. No account or receipt is needed for local workflows.

## Troubleshooting

| Symptom | First check |
| --- | --- |
| OpenShot does not respond or an executable is missing | Run `scripts/doctor`. Check the app's CLI support and the three absolute `VC_` paths. |
| Finder cannot open an OSP | Run `open -na "OpenShot Video Editor" --args "$project"` or use File → Open Project. |
| Too little material | Review skipped files, duplicated content and filters. Add video or shorten the target to at least 60 seconds. |
| Output already exists or overlaps the input folder | Use a sibling directory and a new name. Resume an existing trip with its original job path. |
| A source or project changed | Preserve both versions. Reinspect the saved revision or reindex with a new job. |
| A portrait clip is sideways, snow looks washed out, or a subject disappears | Check the actual rendered image. Timing checks cannot validate subject framing, HDR color or the quality of an edit. |
