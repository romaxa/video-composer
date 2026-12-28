# Release notes

## 0.1.0-rc.4 · Privacy and first-run checks

- The setup examples now use an explicit source folder. The default tests run without an installed Codex CLI or account.
- Optional thumbnail review uses a general prompt when no permitted topic remains. Outfit matches are labelled as people. The selector no longer favors family or skiing tags by default.
- LAN vision profiles with a token now require HTTPS. Approved HTTP transfers without a token still send images unencrypted. The default local cut needs no network server.
- Release tests check packaged text for common personal paths and credential markers. Review the final ZIP manually before sharing.

## 0.1.0-rc.3 · Optional visual selection and action timing

- Use [a local vision model](docs/vision.md) to select shots by theme. The default `quality` mode still runs without a model. A private network server requires a separate approval for the exact batch of thumbnails and job.
- Try `--vision-sampling action` for short, fast movements. It samples twice per second, then spends spare calls on short sequences around peaks. This costs more than adaptive sampling.
- Keep more of the approach and recovery around supported jumps, falls, spins and turns. The editor shortens lower-priority views to keep the duration fixed. Use `--keep` for moments that must appear.
- Compare verified projects with `scripts/check-vision`. Measure sampling near the peak, recovery, complete events and viewer preference separately. Visual classification can still miss or mislabel actions.

## 0.1.0-rc.2 · Local picture and sound checks

- Screen candidate shots for darkness, freezes, low detail and camera shake. Report dark and still intervals after export.
- Separate date groups, warn about possible clock errors and support optional JPEG stills or gentle motion in new general trips.
- Resume the latest verified scripted edit while retaining the original project and export checkpoint.
- Measure stereo RMS over the full movie. Optionally level approved camera audio with short fades in a separate viewing copy.

## 0.1.0-rc.1 · First macOS preview

This release includes the [MIT License](LICENSE) for Video Composer and [credits for the projects we studied](reference/README.md).

### Editing

- Create a linked OpenShot project, reopen it and export an exact 60–300 second movie. Check source integrity, timing, sound and the saved timeline. Each new run has a separate destination.
- Index nested trip folders, identify identical videos by content, resume interrupted work and reuse verified results. Mark complete source ranges to preserve at normal speed.
- Inspect a saved linear project and make a separate shortened, removed, inserted or replaced version. Check its saved revision before applying changes.
- Create a separate viewing copy with optional music, approved original audio, short dissolves and animated reactions.

### Selection and review

- Try local outfit matching with Apple Vision. Check uncertain and missed appearances manually.
- Look for sustained movement around selected trims. Cache numeric scores and discount camera movement when tracking the background. The check can miss very short action and recordings absent from the cut.
- Check which protected moments are missing, partially selected or retimed. Selection, timing and framing are separate checks.

### Changes from the development checkout

- Preserve the last verified export through re-indexing and interrupted runs. Check both the saved project and the movie again on resume, including after a failed check.
- Match time windows to clips in a single pass after sorting. Write full inventories to the index and final reports, keeping progress updates small.
- Check that the finishing destination supports hard links before encoding a viewing copy.
- Added instructions for terminal agents and a compact `scripts/trip --summary` mode. The full source inventory stays in local job files.
- Added a tool check, a synthetic demo, shared tool discovery and explicit environment overrides. Corrected the documentation for recursive jobs, local analysis and optional dependencies.
- Limited each OpenShot edit batch to ten scenes. Later batches reuse the editor's file IDs. Each batch is checked before application.
- Added a reproducible source package with a reviewed file list and SHA-256 checksum. Local settings, trip studies, working media, prototypes and Git history are excluded.

### Known limits

The tested environment is Apple silicon, macOS 26.5.1, Python 3.9.6, OpenShot 4.3.0 and FFmpeg/ffprobe 8.1.2 from Jellyfin. Results on other systems, tool versions and camera formats need independent testing. CLI probe success alone cannot confirm a usable export. External review has no live-provider validation. Audio and clothing heuristics require human review. OpenShot project edits with multiple tracks, speed ramps or transitions require manual editing.
