# Optional visual selection

The default `scripts/trip` job uses local picture checks. Choose `--selection vision` to let an image model describe ordered samples from each clip. A terminal agent that only runs the default command sees no trip frames. Vision needs an existing compatible image server. A paid API, agent framework and cloud account are unnecessary.

## Start on this Mac

Use an already installed local vision model. Disable cloud routes on the **server**, check that the weights are local and verify the service works without internet access. For Ollama, start a dedicated local instance with `OLLAMA_NO_CLOUD=1` and a free port. In another terminal, list its installed models.

```sh
OLLAMA_NO_CLOUD=1 OLLAMA_HOST=127.0.0.1:11479 ollama serve
```

```sh
curl --noproxy '*' http://127.0.0.1:11479/api/tags
```

Save a profile outside the project, for example in `~/Movies/video-composer/local.json`. Use the exact installed model name and replace the placeholder with the full 64-character lowercase digest. Keep the same file for resume. Only set `local_only` after checking the backend and any proxy.

```json
{
  "scope": "local",
  "origin": "http://127.0.0.1:11479",
  "backend": "ollama",
  "model": "qwen3.5:4b",
  "revision": "replace-with-local-model-digest",
  "format": "json_schema",
  "local_only": true
}
```

Use a small folder of video files first. Choose a **new** work folder for every variant. Omit `--group all` for automatic grouping on a mixed archive.

```sh
media="$HOME/Movies/video-composer"
scripts/trip --source "$media/pilot-source" --group all --seconds 60 \
  --selection quality --work "$media/baseline" --summary
scripts/trip --source "$media/pilot-source" --group all --seconds 60 \
  --selection vision --vision-profile "$media/local.json" --vision-max-calls 120 \
  --analysis-brief "jumps and falls" --work "$media/visual" --summary
```

Supported English and Russian topics include jumps, falls, spins, turns, skiing, panoramas, people, travel, fun and overview. The topic stays local. Use a positive integer for the maximum inference calls, including two calibration calls and any retries. Allow enough for every source. The default adaptive pass checks the ends, regular positions every eight seconds and local motion, then samples promising windows more closely. `--vision-sampling dense` uses twelve samples per twelve seconds. Six images fit in one request, with one shared sample between neighboring batches. Read `vision-sampling.json` for positions and denied refinements. A separate local check samples brightness six times per second. It skips sustained darkness in unpinned footage and rejects actions interrupted by it. Dark scenes can be misclassified. A short event can still fall between samples. Check action and reaction in the rendered movie.

## Keep a fast action in view

For a short, active sequence, try a separate job with the same local profile. Choose a new folder so the original film and analysis stay available.

```sh
scripts/trip --source "$media/pilot-source" --group all --seconds 60 \
  --selection vision --vision-profile "$media/local.json" --vision-max-calls 180 \
  --vision-sampling action --analysis-brief "fun jumps falls and spins" \
  --work "$media/action-cut" --summary
```

| Sampling choice | First pass | Extra calls |
|---|---|---|
| `adaptive` | Every eight seconds plus boundaries | Half-second samples in promising regions |
| `dense` | Twelve positions per twelve-second window | None |
| `action` | Every half second plus boundaries | Up to six pictures around each peak, including the approach and follow-through |

The action pass uses about 24 base requests per minute of **source video** plus two calibration calls each time a run needs new model observations. Multiple short clips and exclusions can increase this. The job checks its minimum budget before analysis. It covers all clips before spending extra calls in rounds across sources. It prioritizes model peaks and unfinished actions within each clip, then checks motion cues. Camera movement alone cannot confirm an action. Look for `denied` in `vision-sampling.json` when the budget runs out. For LAN, preparation stages possible positions at six per second plus boundaries. Review the larger manifest before approving. Changing the sampling policy requires a new job.

In any visual sampling mode, a requested action with supporting cues can borrow time from lower-priority views after a complete cut fits. The limit on **each** side is two seconds for a jump or turn and four for a fall or spin. The editor keeps the original action intact and avoids protected intervals, exclusions and detected obstructions. It can move a shared cut into an adjacent lower-priority view without repeating frames. It stops before another action. Strict filters such as `only jumps` or a nonempty `forbid` list disable this extra context. A shortfall still stops export.

The two numbers in `context_frames` record additional frames before and after the observation. These frames can show a landing or recovery even when the model mislabels it. Check the rendered scene before relying on the label.

Vision supports video only. Outfit prompts, photos and Codex review have separate modes. For guaranteed intervals use [the action check](action-review.md) and `--keep`. Put explicit rules in a private JSON file supplied with `--vision-rules`. All fields are optional. Times use seconds. `offsets` maps each original SHA-256 to its start on a shared clock. Use only verified values. Omit unknown offsets. A weight between 0 and 5 adds a local preference.

```json
{
  "exclude": [{"sha256": "replace-with-source-sha256", "start_s": 2, "end_s": 7.5}],
  "forbid": ["dark", "obscured"],
  "weights": {"jump": 2},
  "offsets": {}
}
```

Neighboring requests share one sample. If an action overlaps an ordinary view and the cut would be too short, the selector can recover usable parts of that view outside the action. A view must contribute at least one second.

Some providers describe isolated pictures. A single picture cannot establish an action interval. If the supported shots fall short, the editor may use up to one second of neighboring footage on either side of an eligible non-action shot. It leaves protected intervals and action cores intact, stops at dark or excluded spans and other observations, and disables this extension for strict topic filters. If that still leaves a shortfall, some non-action shots can be recovered from per-picture replies. A `series-` candidate requires three or more consecutive samples in a single request, at most half a second apart, covering at least one second. They must agree on the activity and shot type. The original evidence remains unchanged. The rule cannot create jumps, falls, spins, turns or reactions. If the material is still too short the job reports the available duration and stops before export.

## Structured replies through a proxy

The two calibration images can succeed even when a full batch of six images exceeds the response limit. If a llama-swap alias points to an Ollama model that returns `incomplete_reply`, check that the alias returns the expected model name and the server finished generating JSON. If it ran out of tokens, try adding `"reasoning_effort": "none"` alongside `"format": "json_schema"` in the profile. Use this setting only when the upstream supports it. Direct Ollama already sends it. Test a short synthetic clip before using personal material.

Leave the option out to keep the previous request format and cache keys. The client uses the validated profile throughout the run. Changing the setting requires a new job and a fresh LAN approval. An incomplete response never enters the observation cache.

## Optional server on a private network

Use a separate profile with `scope` set to `lan` and an exact private numeric IPv4 origin with port. Prefer HTTPS with a trusted certificate. Check that the server and any upstream process are local and that its logging policy is acceptable. A client cannot verify a proxy's downstream route.

**LAN profiles that use a token require HTTPS.** Set `token_env` to the name of a local environment variable beginning with `VC_VISION_`. Never save a token in a profile. An HTTP LAN profile with a token fails with `lan_token_requires_https` before any connection. You can still approve an HTTP LAN transfer without a token, but recognizable images will travel unencrypted. A local server at `127.0.0.1` can use a token over HTTP.

With `backend` set to `llama-swap`, supply the chosen alias, a manually pinned SHA-256 revision of the weights, projector and configuration, and optionally an exact `response_model` when the server returns a distinct name. Use `format` of `json_object` for servers without schema support.

```sh
scripts/trip --source "$media/pilot-source" --group all --work "$media/lan-check" \
  --selection vision --vision-profile "$media/lan.json" --vision-max-calls 120 \
  --analysis-brief "overview" --prepare-vision
```

Preparation creates a private `vision-stage` with regenerated JPEGs, a manifest and a pending `vision-grant.json`. It sends nothing and uses no model calls. The staged set includes possible refinements, up to 512 MiB. If preparation stops, the `resume` command in `run-report.json` keeps `--prepare-vision`. It rebuilds the set in the same job and checks the images before publishing `vision-manifest.json`.

Inspect the recipient, revision, number of images, size, digest and sample contents. The owner can change just the decision field to `approved` or `rejected`. An agent needs an actual decision for the displayed manifest. A previous Codex receipt cannot authorize this job. After approval, use the command in the completed preparation report. For the first set in a fresh job, run

```sh
scripts/trip --resume "$media/lan-check" --vision-approval "$media/lan-check/vision-grant.json" --summary
```

Running `--prepare-vision` again keeps earlier images and decisions. A fresh set gets a separate folder and pending receipt. Check `stage` in the active manifest for its folder and `--vision-approval` in the saved command for the exact receipt. Even identical pictures in the new set need a fresh decision. Failed preparation leaves the last published set active.

Only the fixed instruction, model settings, ordered JPEGs, opaque per-batch identifiers and relative offsets are sent for analysis. Originals, names, notes, audio and GPS stay local. Both staged images and model observations are sensitive. Keep the job private. Changing the recipient, model or approved images requires a new preparation.

## Check results and continue

Check `reason` in the local `run-report.json` before resuming.

- **Connection lost.** A temporary failure gets up to 300 seconds for the request and its retries together, subject to the remaining call budget. The job continues automatically with the same model if the server recovers. Direct Ollama retries check the pinned revision again before resending. After `vision_unavailable`, restore the same service and resume. A revision mismatch stops the job.
- **Approval required.** For LAN, repeat the approved `--vision-approval` command above. Before each inference attempt, including retries, the job rechecks the grant and manifest. Analysis requires the exact approved JPEGs in order. A new LAN job using `--vision-reuse` without a grant reads only validated observations from the previous job. A cache miss stops with `approval_required` before any server request.
- **Call limit reached.** Each run that needs new observations starts with two calibration requests. Calibration, analysis and their retries each consume a call before transmission, even if interrupted. A run served entirely from cache needs no calibration. Resume keeps the original budget in `vision-budget.json`. Waiting cannot clear `budget_exhausted`. It can also mean the initial budget cannot cover the base pass. Optional refinements can be denied while the base cut still completes.
- **Invalid budget.** New jobs create the counter before saving `trip.json`. The recipe pins the counter version and job ID. A missing, damaged or foreign counter stops analysis with `invalid_budget` before any server request. Restore the latest counter from this job only if its usage is known. Otherwise keep the job and start a separate one with an explicit limit.

For a cost comparison, save a copy of each job's `run-report.json` **before** running `--resume`. Each invocation replaces that file. `scripts/check-vision` reads the latest invocation's processing time and request counts. A cached resume can show zero requests even when earlier attempts used the model. For a job that needed several attempts, use `cumulative_processing_seconds` for elapsed processing time and add the request counts and bytes from each saved report once. Keep those reports private.

```sh
scripts/trip --resume "$media/visual" --summary
scripts/check-vision --baseline "$media/baseline" --variant "$media/visual" \
  --output "$media/comparison" --blind
open "$media/comparison/watch"
```

Use the attempt printed by the job. For example, to open the first successful attempt in a fresh job, run

```sh
open "$media/visual/attempt-001/first-film.mp4"
open -na "OpenShot Video Editor" --args "$media/visual/attempt-001/first-film.osp"
```

`vision_calls` counts analysis requests. `probe_calls` counts calibration. The counters `probe_bytes` and `vision_bytes` split attempted JSON request body bytes, including retries and base64 overhead. They exclude transport headers and replies. `sent_frames` counts transmitted image slots including repeats. `accepted_frames` counts slots acknowledged by validated replies. `cached_frames` counts reused slots. These counts cannot establish how much attention the model paid to a frame. Inspect `vision-observations.json`, `vision-decisions.json` and `selection-trace.json` in the attempt folder. An unsuccessful reply stops selection. No automatic fallback changes providers or modes. Resume uses the original limits and verified batches. To change topic or increase the budget, start a fresh job with the original selection options and `--vision-reuse "$media/visual"`. With a LAN profile and no new grant, reuse only reads cached observations using the original manifest. A missing batch stops the job without contacting the server. Prepare a new manifest for any additional analysis. A verified export can be returned without analysis. Use a fresh directory for a cold timing run.

Use a second `--variant` to compare three films. Keep a separate reference file out of the source tree. Only the comparison process reads `--labels`. Event view ranges are half-open frames at 30 fps, with one peak inside each range. Multiple views share the same event ID. An optional negative interval records camera shake or an obscured lens. Mark `forbidden` to count any use of that interval as a violation.

```json
{
  "events": [{"id": "e1", "action": "jump", "views": [
    {"sha256": "replace-with-source-sha256", "start": 60, "peak": 90, "end": 150}
  ]}],
  "negative": [{"sha256": "replace-with-source-sha256", "start": 300, "end": 390, "forbidden": true}]
}
```

For each labelled event, `near_peak` counts a sample inside the event within ten frames of its peak. `recovery` requires one continuous shot from the peak through the end. `complete` requires the entire event in one shot. `recognized` checks the model label at the peak independently. Several angles of the same event count once. A sampling opportunity alone cannot establish recognition.

Each comparison links selections to scores and evidence IDs. An unchanged timeline with scores has `scored_same_edit` in the report. The command rejects pinned jobs and changed or unmatched sources. Show only the files under `watch` before collecting preferences and corrections. Keep `blind-key.json` and `comparison.json` private. Compare event coverage, false detections and time alongside viewer preference. Different cuts alone do not establish better editing.
