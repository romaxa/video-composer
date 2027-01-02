# Development and release checks

This project runs directly from its source directory. The launchers add `src` to the Python import path. Keep the directory layout and executable permissions when moving the package. The Python core uses the standard library.

## Code map

| Area | Main files | Responsibility |
| --- | --- | --- |
| Commands and preflight | `scripts/`, `cli.py`, `preflight.py` | Parse arguments, discover executables and reject overlapping source and work folders. |
| Planning and recovery | `model.py`, `archive.py`, `recovery.py`, `trip.py`, `moments.py` | Index and deduplicate sources, allocate protected intervals, sample free time and resume jobs. |
| Optional selection | `outfits.py`, `outfit_vision.swift`, `select.py`, `sampling.py`, `review.py` | Produce local evidence, apply constraints and gate optional thumbnail review. |
| Visual selection | `vision.py`, `vision_provider.py`, `vision_cache.py`, `vision_select.py`, `vision_eval.py` | Sample frames, validate observations, select whole actions and measure verified cuts against separate labels. |
| Assembly and verification | `pipeline.py`, `openshot_cli.py`, `verify.py` | Save a linked project, reopen, export and check the result against the plan. |
| Revisions | `edits.py` | Inspect the saved revision, apply a checked change to a separate version and verify it. |
| Action and finishing | `action.py`, `motion.py`, `finish.py`, `reaction.swift` | Check protected ranges, propose motion review and render separate viewing copies. |
| Scene annotations | `annotations.py`, `annotation_vision.py`, `annotation_travel.py`, `annotation_tile.py` | Generate or validate a movie-specific plan, then render labels and emoji. |
| Soundtracks | `soundtrack.py`, `music_analysis.py`, `music_gallery.py` | Rank local recordings, audition excerpts and apply the chosen mix. |
| Evaluation | `pilot.py` | Score independently labeled observations against a verified trip job. |

OpenShot projects use a 30 fps clock with an exclusive end. One frame belongs to only one interval at a cut. The OpenShot adapter converts the final range to the editor's inclusive export arguments. A native project has one continuous track. File aliases live within one edit batch. Later batches refer to OpenShot's returned file IDs. Save only after all batches succeed. Standalone annotations and music mixes also support constant 30000/1001 fps movies.

## Test locally

Use synthetic data for automated tests. Keep the original media and generated outputs outside the repository. Run the commands from the release root on macOS with the required editing tools and Swift compiler.

```sh
PYTHONPATH=src python3 -B -m unittest discover -s tests -v
VC_NATIVE=1 \
  VC_OPENSHOT="/Applications/OpenShot Video Editor.app/Contents/MacOS/openshot-qt" \
  VC_FFMPEG="/Applications/Jellyfin.app/Contents/MacOS/ffmpeg" \
  VC_FFPROBE="/Applications/Jellyfin.app/Contents/MacOS/ffprobe" \
  PYTHONPATH=src python3 -B -m unittest discover -s tests -p 'test_*.py' -v
```

The native run creates temporary projects and exercises real OpenShot sessions. Some tests use FFmpeg or Swift even in the first command. Mocked external review tests exercise the approval and validation code without contacting a provider.

OpenCV and NumPy are optional. To test movement tracking in a local environment that already has them, use

```sh
VC_MOTION=1 PYTHONPATH=src python3 -B -m unittest discover -s tests -p test_action.py -v
```

To set up that environment separately, use `python3 -m venv .venv`, activate it with `source .venv/bin/activate`, then run `python -m pip install opencv-python-headless`. Installing packages may require a download. The motion launcher can also reuse an existing offline uv cache. The optional ambience helper has its own dependencies in the [finishing guide](finishing.md).

### Test a large unattended trip

Allow **8 GB free** on the temporary volume outside the checkout. The test decodes and imports a one-second sample into OpenShot before generating two 40-second raw `uyvy422` MOV files at 1280 × 720 and 30 fps. The two originals and one copy need about 6.65 GB before the sample and export. The test uses synthetic media with no external requests.

```sh
VC_NATIVE=1 VC_LARGE=1 \
  VC_OPENSHOT="/Applications/OpenShot Video Editor.app/Contents/MacOS/openshot-qt" \
  VC_FFMPEG="/Applications/Jellyfin.app/Contents/MacOS/ffmpeg" \
  VC_FFPROBE="/Applications/Jellyfin.app/Contents/MacOS/ffprobe" \
  PYTHONPATH=src:tests python3 -B -m unittest -v test_trip.TripTest.test_large_unattended_export
```

Expect one passing test with no skips. It counts 1,200 decoded frames per original and requires at least 3,000,000,000 bytes across two distinct SHA-256 hashes. The copy and damaged file do not count. With standard input closed, the test runs `scripts/trip`, reopens the project in a fresh session and checks 1,800 frames, stereo sound and silence. It then runs the saved resume command and compares the source and output hashes and attempt folders. Temporary files disappear when the test exits normally.

## Build the source archive

1. Update the version in `src/video_composer/__init__.py` and the release notes. Keep `release-files.txt` sorted, one reviewed relative path per line. Include the root `LICENSE` file with the complete MIT notice. Only the public credits guide at `reference/README.md` ships from the reference directory.
2. Run the tests. Use `scripts/package-release` to create the source ZIP and checksum in `~/Movies/video-composer/releases`. To compare builds, specify a new directory with `--output`. Existing files are preserved.
3. From the archive directory, verify the checksum with `shasum -a 256 -c video-composer-0.1.0-rc.8.zip.sha256`. Inspect the archive list and text for private material. Extract into a fresh folder, run the tests from there, run `scripts/doctor --demo`, and open the MP4 and OSP. Try an independent Mac before broad distribution.

Write public guides in English. The packager checks every Markdown file on the release list for Cyrillic text, including the source for the public `AGENTS.md`. If it stops, translate the passage at the reported file and line, then rebuild. Review the wording manually too. This check detects Cyrillic characters only. Russian input examples belong in the automated tests.

The manifest is an explicit list because the development workspace can have uncommitted changes and private history. The packager also copies the reviewed `docs/agent-guide.md` into the ZIP as `AGENTS.md`. This keeps development-machine instructions out of the release. Package the reviewed source snapshot without Git metadata. Never attach a working trip directory to an issue. The ZIP contains no trip footage, models, credentials, third-party executables or installation service.
