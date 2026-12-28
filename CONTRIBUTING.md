# Contributing to Video Composer

## Make a first change

Run commands from the extracted source folder on macOS. The CLI runs directly
from source with Python 3.9 or later. See the [setup instructions](README.md#set-up)
for OpenShot, FFmpeg and ffprobe, and the [configuration guide](docs/CONFIGURATION.md)
if `scripts/doctor` cannot find a tool.

For a small first change, add a case to the invalid duration test in
`tests/test_cli.py`. For example, try `"1e2"`. The parser in
`src/video_composer/cli.py` accepts whole seconds from 60 through 300.
The test checks that invalid input returns exit code 2 before preflight.
Run it before and after your change without opening OpenShot.

```sh
PYTHONPATH=src python3 -B -m unittest discover -s tests -p test_cli.py -v
```

The parser prints expected errors during these tests. Look for `OK` at the end.

## Check your changes

Follow the style of nearby functions and tests. Use temporary directories and
synthetic inputs for regression tests. For a change that crosses modules, use
the [architecture guide](docs/ARCHITECTURE.md) to trace the affected commands.

Run the default suite with FFmpeg, ffprobe and the Swift compiler available.

```sh
PYTHONPATH=src python3 -B -m unittest discover -s tests -v
```

- For project or export changes, prefix that command with `VC_NATIVE=1` to
  exercise real OpenShot sessions.
- For motion tracking, install OpenCV and NumPy in the test environment and
  prefix the command with `VC_MOTION=1`. See [development and release checks](docs/development.md)
  for the focused command and environment setup.

## Report a bug without sharing footage

Try reproducing an export problem with `scripts/doctor --demo`. It uses FFmpeg's
`libx264` encoder to generate three silent clips under `~/Movies/video-composer/`.
On success, use the printed `open` commands to check the one-minute MP4 and
editable OpenShot project.

Include the command, expected and actual results, macOS and tool versions,
and whether the demo reproduced the problem. Share only the relevant error
lines after removing names, paths and credentials. Keep original media,
projects, job folders and full logs private. Leave external review disabled.

## Prepare a patch or pull request

- Keep the diff focused on one change. Explain the user-visible effect and
  update affected examples.
- List the checks you ran and any you skipped. For a bug fix, include a
  regression test or steps to reproduce the failure.
- Add new files intended for the source ZIP to [release-files.txt](release-files.txt)
  in sorted order. Use relative paths without spaces and preserve the
  [MIT license notice](LICENSE) when redistributing the source.
- Review the complete diff and new files for local paths, generated output
  and private material before sharing.
