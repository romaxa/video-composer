# Optional titles and emoji

Leave `--annotations` at its default of `off` on `scripts/compose` and `scripts/trip` for the usual clean export. Choose `titles`, `emoji` or `both` to add a separate viewing copy. Short overlays fade in and out near a corner. The master, OpenShot timeline and its verification report stay intact.

Use an upright SDR MP4 with one constant-rate 8-bit 4:2:0 video stream, even dimensions, a known frame count and 12–120 fps. The first picture must be within one frame of the movie start. Rendering re-encodes the picture and checks that copied audio stays in sync. A subsequent soundtrack pass requires 30 or 30000/1001 fps.

## Review the suggestions first

Start the dedicated local Ollama server and create a [vision profile](vision.md) with the installed model name, digest, `scope` set to `local`, and `local_only` set to true. Use local weights with cloud routes disabled. The annotation generator accepts only a loopback Ollama profile. It checks the model revision and runs two calibration requests before sending in-memory JPEG samples. It never uses the external review service, a LAN profile or a geocoding service.

```sh
media="$HOME/Movies/video-composer"
film="$media/weekend/first-film.mp4"
out="$media/weekend/review"
scripts/annotate "$film" --annotations both --annotation-style travel \
  --annotation-profile "$media/local.json" --plan-only --output "$out/annotated.mp4"
```

The result is `annotations.json` beside the requested output. Check the text, timing and placement. The model compares pairs of images and suggests a short English title, an emoji topic and an open corner. It can misread a scene or miss a brief event. Similar topics are spaced out and low-confidence suggestions are dropped. If none qualify, the command reports the problem and leaves the movie alone. The default `--annotation-max-calls 30` includes calibration and retries.

If a retry uses up the call budget, the command keeps accepted cues and reports how many windows it reviewed. With no accepted cues it stops. Check uncovered sections before rendering.

Only rendering requires Pillow 9.2 or newer. Use the Python environment that runs the command, for example `python3 -m pip install 'Pillow>=9.2'` in an activated virtual environment. Install DejaVu Sans and Serif on Linux or WSL and Noto Color Emoji for emoji. macOS uses installed system fonts and Apple Color Emoji. FFmpeg and ffprobe follow the [tool settings](CONFIGURATION.md).

```sh
scripts/annotate "$film" --plan "$out/annotations.json" --output "$out/annotated.mp4"
scripts/annotate "$film" --plan "$out/annotations.json" --annotations titles \
  --annotation-style minimal --output "$out/titles.mp4"
```

The dedicated `scripts/annotate` command defaults to `both`. With a saved plan it works offline without a model. It rejects an existing output, a plan for a different input hash, and overlapping or out-of-range cues. Choose a fresh folder to generate a second plan. When a render fails after generation, reuse the saved plan.

## Edit the plan

Keep the generated `schema_version` of 1, `source_sha256`, `style` and `cues` array. For manual planning you can also create this JSON yourself with the SHA-256 of the exact input MP4. Replace a cue in the array with an object like this one.

```json
{
  "at": 12.5,
  "duration": 3,
  "corner": "bottom-left",
  "title": "Along the shore",
  "subtitle": "Summer",
  "emoji": "🛶"
}
```

- `at` uses seconds on the final movie clock. Keep the array sorted. A plan supports 1–100 cues. Each lasts 0.5–15 seconds, defaulting to three seconds.
- Use `bottom-left`, `bottom-right`, `top-left` or `top-right`. The default is `bottom-left`.
- Each cue needs a single-line title of up to 56 characters or a supported emoji. A subtitle of up to 70 characters can accompany a title. Emoji choices include 🎆, ✨, 🛶, 🌊, 🌲, 🏡 and 🎿. The full topic list is in `src/video_composer/annotation_vision.py`.
- `minimal` favors short, infrequent labels. `cinematic` is the default and uses serif titles. `playful` uses rounded labels and a lighter tone. `travel` describes activities and scenery. Overriding the style when rendering a saved plan changes the design and retains the wording.

Travel mode can add a date from the input movie to the first title. Review it because the creation time can be the export date. To show a place, supply `--places` with a private JSON file such as `[{"name":"Lake","lat":45.0,"lon":-90.0,"radius_km":2}]`. The closest matching label within its radius is used only when the movie contains valid ISO 6709 GPS tags. The model never receives these tags or the place list. Many exports omit both GPS and recording date. You can always supply a subtitle manually.

## Create the viewing copy in one pass

```sh
scripts/compose "$media/clips" 90 weekend-02 --annotations both \
  --annotation-profile "$media/local.json" --annotation-style cinematic
scripts/trip --resume "$media/trip" --annotations emoji \
  --annotation-profile "$media/local.json" --annotation-style playful --summary
```

Composition writes `annotations.json` and `annotated.mp4` beside the normal export. When `--finish` is also present, the input is `finished.mp4`. Trip jobs use a fresh `annotations-001` folder beside the verified movie, incrementing the number on subsequent explicit requests. A plain resume never requests new annotations. The selection profile and the annotation profile are independent.

The renderer uses H.264, copies audio streams and omits chapters and global metadata. It checks the dimensions, frame count, rate, audio stream properties and input hash before publishing the copy. The standalone command also accepts `--encoder h264_videotoolbox` on a compatible Mac. Keep plans private and watch the finished copy before sharing.
