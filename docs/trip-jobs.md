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
scripts/trip --resume "$job" --index-only
scripts/trip --resume "$job"
open "$job/run-report.json"
```

The second command checks the index again and reuses unchanged probes. Skip it if you want to go straight to the film. The last trip command uses the duration, source and selection settings saved in `trip.json`. Keep the original job folder in place. Point `--resume` at that folder, one level above `attempt-001`. Only one process can run the job at a time.

If indexing or LAN preview preparation stops early, the saved command keeps `--index-only` or `--prepare-vision`. After indexing succeeds, the next command can start the film. If you move the job during a run, checkpoint writes stop when the folder identity changes. Restore the original folder before resuming. The last report may still show work in progress.

Keep source files unchanged while processing. A change detected during preview decoding stops the job before it can cache the result or send the preview. An error saving probe data also stops indexing and leaves the last complete index in place. Check free space and permissions in the job folder, then resume.

If someone replaced a clip while an older version was analysing it and later restored the original, start a fresh job. The old cache cannot establish which clip produced those previews. Normal resumes keep valid results to avoid repeating analysis and consuming model calls.

### Choose the footage

- **Indexing.** The scanner searches subfolders and distinguishes files by full path. On the first run it reads the full contents of every supported video that passes `ffprobe`. It compares SHA-256 hashes to keep one copy of each exact duplicate. See `index.json` for reasons it skipped files, hidden folders and symbolic links.
- **Dates.** A gap of more than seven days starts a new group. Undated files form their own group. By default, the planner uses the group with the most footage. If you protect moments with `--keep`, it uses only the groups containing those moments. Use `--group 2` to choose a particular group or `--group all` to include every group. Your selection must include all protected moments. The original timestamps stay intact.
- **Picture quality and photos.** A general local cut looks for alternatives to dark, frozen, blurry or shaky shots. Use `--selection time` to skip this check. To include JPEGs, add `--photos still` or `--photos motion`. Keep the `photos/` folder beside the project.
- **Clothing.** To filter by outfit, start a job with `--outfit 'A=blue jacket' --analysis-brief 'only A'`. Outfit filters and external review cannot be combined with `--keep`, `--group`, `--photos` or `--selection`. See [Select clips by outfit](local-selection.md) for options and limitations.

### Find the stopping point

Keep the job folder private. Open `run-report.json` locally and check `stage`, `status`, `reason` and `unverified_export`. The `resume` field gives the command to run from the project root, including any review options. Each invocation replaces this report. Its `processing` section separates indexed, processed and reused files from duplicates and other skips. The last complete inventory lives in `index.json`.

Use `--summary` for a terminal agent. It shows the job name and selected counts. On failure it gives a short reason and directs you to the local report for the command. When `cleanup_required` is true, check the original OpenShot session before retrying. Source paths, tool diagnostics and approval paths stay out of the summary. Choose a neutral job name.

| What happened | What to do |
| --- | --- |
| One file is unreadable | Check its skip reason. Indexing can continue with the other files. An exact copy has a separate `duplicate_of` entry. |
| The whole archive disappears | Reconnect the original volume at the saved path. The job gives it up to 300 seconds and continues automatically after the archive checks pass. After `archive_unavailable`, restore access and run the saved command. For `archive_changed`, check the mount and original files before retrying. A partial scan cannot replace the complete index. |
| Too few eligible frames | Check `available_frames` and `missing_frames` at 30 fps. A deficit of 300 frames means ten seconds. A value of `null` means the count is unknown. No matches means zero available frames. Add eligible material or start a new job with a shorter duration or different filters. |
| Analysis stopped | Resume with the same settings. The job checks file identity, size and timestamps, and compares selected content against the index. It can reuse completed screening results, 120-second Apple Vision outfit chunks and validated review batches. See [visual selection recovery](vision.md#check-results-and-continue) for model connection and budget limits. |

External review is off by default (`--review-mode none`). If you explicitly enabled Codex review, `codex_usage_limit` stops the job immediately without resending the batch. The detector recognizes specific terminal `turn.failed` events from `codex-cli 0.180.0` with a positive failure exit code. Other formats and versions can yield a generic review failure. Text in an image, model reply or diagnostic cannot establish a quota limit.

Once the quota returns, run the saved command with the original `--review-codex-home` and `--review-approval`. Resume checks the approval again before sending and starts with the first unconfirmed batch for unchanged inputs. A missing, changed or revoked receipt can stop the job with `approval_required`.

### Recover an export and open the latest cut

1. **Check for an active writer.** If the report says `export_unconfirmed` or `cleanup_required` is true, OpenShot may still be writing. Keep both copies of `export-state.json`, in the job and the attempt. With matching records and known `session_id` and `job_id`, resume can query that exact export. A running or unknown state blocks another render. If the job ID is missing or the records disagree, inspect the original OpenShot session and destination manually. Never delete the records to force a retry. If identification remains impossible, start a separate job only after confirming the writer has stopped.
2. **Resume a stopped export.** Leave the partial MP4 in place. With unchanged inputs and settings, resume validates `pending-cut.json`, the cut list and its supporting files before reusing the scenes. A fresh attempt encodes the full timeline from frame one. A confirmed interruption during archive loss can trigger one automatic retry after reconnection. If only publication was interrupted, a matching verified report can spare you another encode.
3. **Open the verified pair.** Use the two printed `open` commands only after `status` is `verified`. The examples above show the first attempt. Reindexing or an interruption preserves `verified-export.json`, which identifies the last verified attempt. Resume checks the project and movie before returning them. If the result includes `edit`, use `film.mp4` and `film.osp` from that verified edit. If a manual save changed either file, keep your changes and use a separate job for a new automatic cut.

New `verified-export.json` records use schema version 2. They bind the selected attempt to the run identifier (`run_id`) and the exact contents of its report (`report_sha256`). Resume upgrades a version 1 record only after verifying the saved result. If an old report lacks enough evidence to match it to this job, keep that folder intact and use a new one.

When upgrading from rc.7 or earlier, keep the job folder and originals in place. The first resume can recheck all recorded file hashes and repeat media probes. A changed file or a slow archive can prevent this check from finishing. If verification fails, preserve that folder and start a new job.

Resume follows the edit history back to the original `first-film.osp`. Versions made from an independent Save As copy stay separate. Keep the intermediate edit folders and their reports together.

## Edit a saved project

Save your project in OpenShot before requesting an edit in chat. For example, ask “In the current saved film, shorten scene 2 to five seconds and keep the volume of scene 1 unchanged.” The agent reads the project again and uses that exact revision.

To make the same edit in Terminal, check that scene 2 lasts longer than five seconds. Use the path of your latest saved project. This example uses the first version of the film.

```sh
project="$job/attempt-001/first-film.osp"
snapshot=$(scripts/edit-film inspect "$project") && printf '%s\n' "$snapshot"
```

Check the numbered scenes locally. The output can contain private paths and labels. Continue only if scene 2 is the intended clip and lasts more than 150 frames. Keep the same terminal session. If you save the project again, start over with a new inspection.

```sh
revision=$(printf '%s\n' "$snapshot" | python3 -c 'import json,sys; print(json.load(sys.stdin)["revision"])') &&
  scripts/edit-film shorten "$project" --scene 2 --frames 150 --revision "$revision"
```

Scene numbers start at 1. For `shorten`, specify the new length in frames at 30 fps. The `remove` command deletes a scene and shifts later clips to close the gap. Use `replace` to change a scene or `insert` to add a clip after it. Use scene 0 to insert at the beginning. Both `replace` and `insert` require `--index "$job/index.json"` and `--query`. Check the matches before applying the edit.

```sh
scripts/edit-film find --index "$job/index.json" --query 'mountain'
```

The search checks words in relative source paths, local participant labels, actions and existing analysis tags. The edit uses the first unused interval in the results that is long enough. An empty result means there is no confirmed match for those words. Search cannot infer what appears in unlabeled footage.

Each edit saves a new `film.osp` and `film.mp4` in `edit-001`, `edit-002` or a later folder. The file `changes.json` records the cuts before and after the edit and the operations applied. Open only versions that passed verification in `report.json`. Use the new project for further edits.

Scripted edits support a single continuous track at 30 fps. They stop if the timeline has clips on multiple tracks, transitions, overlaps, gaps or speed changes. Incomplete OpenShot output or a revision conflict also stops the edit. Verification compares the retained clips' properties, including effects and volume. If you intentionally mute all source audio, the strict audio check may reject the export.

**Editing limits.** Keep the project closed while a script is editing it. Use only the index from the same trip. Keyword search can match several recordings and the editor selects the first unused interval that fits. It cannot guarantee a particular take or enforce the original trip's protected moments and exclusions. Use OpenShot directly for ambiguous matches or constrained edits. Save manual changes to a separate copy if you need to resume the original verified job later.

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
