# Trip jobs and OpenShot edits

Run this one-minute cut from the project root. Replace `$HOME/Movies/trip-clips` with the folder containing your recordings. If you have a folder or symbolic link at `~/Movies/video-composer/current-source`, you can omit `--source`. The job saves the resolved folder path so you can point the link elsewhere later.

```sh
scripts/trip --source "$HOME/Movies/trip-clips" --seconds 60
```

The command picks the next available folder, such as `trip-001` or `trip-002`, and prints the exact command to resume the job. After verification it prints commands to open the movie and project. A first run might give you these paths.

```sh
job=~/Movies/video-composer/trip-001
open "$job/attempt-001/first-film.mp4"
open -na "OpenShot Video Editor" --args "$job/attempt-001/first-film.osp"
```

## Index and resume a trip

If you already know which moments to keep, add `--keep keep.json` when creating a general local job. The cut preserves each marked interval at normal speed and spreads the remaining time across the archive. The job saves your choices. See [Keep the whole action](action-review.md) for the file format and a local check for motion beyond the chosen clips.

To build the index before exporting, choose a new folder with `--work`. Use that same folder with `--resume` on subsequent runs. Set the duration once, between 60 and 300 seconds. If you timed how long it took to set up the job, use `--setup-seconds` to record it. Otherwise the setup time remains unknown.

```sh
job=~/Movies/video-composer/ski-trial
scripts/trip --source "$HOME/Movies/trip-clips" --work "$job" --seconds 90 --index-only
scripts/trip --resume "$job"
open "$job/run-report.json"
```

### Choose the footage

- **Indexing.** The scanner searches subfolders and distinguishes files by full path. On the first run it reads the full contents of every supported video that passes `ffprobe`. It compares SHA-256 hashes to keep one copy of each exact duplicate. See `index.json` for reasons it skipped files, hidden folders and symbolic links.
- **Dates.** A gap of more than seven days starts a new group. Undated files form their own group. By default, the planner uses the group with the most footage. If you protect moments with `--keep`, it uses only the groups containing those moments. Use `--group 2` to choose a particular group or `--group all` to include every group. Your selection must include all protected moments. The original timestamps stay intact.
- **Picture quality and photos.** A general local cut looks for alternatives to dark, frozen, blurry or shaky shots. Use `--selection time` to skip this check. To include JPEGs, add `--photos still` or `--photos motion`. Keep the `photos/` folder beside the project.
- **Clothing.** To filter by outfit, start a job with `--outfit 'A=blue jacket' --analysis-brief 'only A'`. Outfit filters and external review cannot be combined with `--keep`, `--group`, `--photos` or `--selection`. See [Select clips by outfit](local-selection.md) for options and limitations.

### Recover a job and open the latest cut

Keep the entire job folder private. The file `run-report.json` records status, timing, reuse statistics and the resume command. The index in `index.json` includes source paths and file details.

- After a successful export, `verified-export.json` points to the last verified attempt. Reindexing or interrupting a run preserves this pointer. If the inputs and settings match, resume checks both the project and the movie before reusing them. If you changed either file, resume stops. Keep your manual edits and start a separate job for a new automatic cut.
- If the resume result includes an `edit` field, open `film.mp4` and `film.osp` in that verified edit's folder. The original project stays separate.
- After an interruption, repeat the printed resume command. The tool checks the device, file ID, size and modification and change times. It also compares the contents of each selected source against the index. It saves completed Apple Vision outfit analysis in 120-second chunks. For optional external review it saves only validated batch responses. An interrupted batch must run again.
- If export fails, the index and analysis survive. Each new OpenShot attempt gets a separate folder and starts encoding from the beginning. The unfinished file stays in the earlier folder. Resume can reuse a verified project and movie if both are unchanged.
- External review is off by default (`--review-mode none`). Sending thumbnails to Codex requires separate approval. When resuming such a job for export, supply `--review-codex-home` and `--review-approval` again.

## Edit a saved project

Save your project in OpenShot before requesting an edit in chat. For example, ask “In the current saved film, shorten scene 2 to five seconds and keep the volume of scene 1 unchanged.” The agent reads the project again and uses that exact revision.

To make the same edit in Terminal, check that scene 2 lasts longer than five seconds. Use the path of your latest saved project. This example uses the first version of the film.

```sh
project="$job/attempt-001/first-film.osp"
scripts/edit-film inspect "$project"
revision=$(scripts/edit-film inspect "$project" | python3 -c 'import json,sys; print(json.load(sys.stdin)["revision"])')
scripts/edit-film shorten "$project" --scene 2 --frames 150 --revision "$revision"
```

Scene numbers start at 1. For `shorten`, specify the new length in frames at 30 fps. The `remove` command deletes a scene and shifts later clips to close the gap. Use `replace` to change a scene or `insert` to add a clip after it. Use scene 0 to insert at the beginning. Both `replace` and `insert` require `--index "$job/index.json"` and `--query`. Check the matches before applying the edit.

```sh
scripts/edit-film find --index "$job/index.json" --query 'mountain'
```

The search checks words in relative source paths, local participant labels, actions and existing analysis tags. The edit uses the first unused interval in the results that is long enough. An empty result means there is no confirmed match for those words. Search cannot infer what appears in unlabeled footage.

Each edit saves a new `film.osp` and `film.mp4` in `edit-001`, `edit-002` or a later folder. The file `changes.json` records the cuts before and after the edit and the operations applied. Open only versions that passed verification in `report.json`. Use the new project for further edits.

Scripted edits support a single continuous track at 30 fps. They stop if the timeline has clips on multiple tracks, transitions, overlaps, gaps or speed changes. Incomplete OpenShot output or a revision conflict also stops the edit. Verification compares the retained clips' properties, including effects and volume. If you intentionally mute all source audio, the strict audio check may reject the export.

## Evaluate a real trip

Record setup time and whether you reviewed the entire archive. Use the original video's timeline at 30 fps, counting from frame zero. Copy absolute source paths from `index.json`. For a trip with two participant labels, save observations like these in `$job/observations.json`.

```json
{
  "reviewed_entire_archive": false,
  "frames": [
    {"source_path": "/absolute/other/video.mp4", "frame": 300, "participants": ["A","B"], "case": "together"},
    {"source_path": "/absolute/other/video.mp4", "frame": 540, "participants": [], "case": "similar"}
  ]
}
```

```sh
scripts/check-pilot "$job" "$job/observations.json"
open "$job/pilot-report.json"
```

Record observations independently of the predictions. If you used reference images, the check requires their source information and excludes every video used for a reference. For each participant and type of case, the report counts correct detections, false positives and missed appearances on the frames you labeled. It counts uncertain frames separately. For a trip without outfit labels, supply only `reviewed_entire_archive`. Synthetic tests cannot establish accuracy on your personal footage.

## Select clips with a local model

Opt in with `--selection vision`. See the [vision guide](vision.md) for setup, limitations, reruns and comparisons. To use a different computer on your local network, first prepare the thumbnails and approve that specific set for the job.
