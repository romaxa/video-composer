"""An offline soundtrack comparison page. Media tags are untrusted plain text."""

from __future__ import annotations

import math
import re
from html import escape
from string import Template


def _label(value, fallback=""):
    if not isinstance(value, str):
        return fallback
    text = " ".join("".join(c if c.isprintable() else " " for c in value).split())
    # Some libraries put filenames or URLs in tags. Ignore spaced genre
    # separators for this check and allow a single slash in names like AC/DC.
    if not text or re.search(
        r"\\|(?:^|\s)(?:[~/]|\.\.?/|\w+:/)|/.*/|\.(?:mp3|m4a|aac|wav|flac|ogg|opus|aiff?)\b",
        text.replace(" / ", " "), re.IGNORECASE,
    ):
        return fallback
    return escape(text[:140])


def _positive(value, limit):
    return type(value) in (int, float) and 0 < value <= limit and math.isfinite(value)


def _choice(item, number):
    filename = item.get("preview")
    if (type(item.get("number")) is not int or item["number"] != number
            or filename != f"preview-{number:02d}.mp4"):
        raise ValueError("Number previews in order, starting with preview-01.mp4.")
    title = _label(item.get("title"), f"Track {number}")
    artist = _label(item.get("artist"), "Unknown artist")
    bpm, length = item.get("bpm"), item.get("duration")
    tempo = f"≈ {round(bpm)} BPM" if _positive(bpm, 500) else "Tempo unknown"
    facts = [_label(item.get("genre")), tempo]
    if _positive(length, 86400):
        minutes, seconds = divmod(round(length), 60)
        facts.append(f"{minutes}:{seconds:02d} track")
    specs = " · ".join(filter(None, facts))
    pressed = "true" if number == 1 else "false"
    return f"""<button type="button" aria-pressed="{pressed}" data-src="{filename}" data-id="{number}">
      <span class="num">{number:02d}</span>
      <span><strong dir="auto">{title}</strong><span class="artist" dir="auto">{artist}</span>
      <small>{specs}</small></span>
    </button>"""


def gallery(options: list[dict], theme: str) -> str:
    """Write the returned HTML beside the numbered preview files."""
    if not 1 <= len(options) <= 6:
        raise ValueError("Choose one to six soundtrack previews.")
    choices = "\n".join(_choice(item, i) for i, item in enumerate(options, 1))
    hint = (
        "Switch tracks at the same moment in the film."
        if len(options) > 1 else "Play the excerpt to check the music against the picture."
    )
    return _PAGE.substitute(choices=choices, theme=_label(theme, "Custom"), hint=hint)


_PAGE = Template("""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; media-src 'self' file:;
  style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>Soundtrack preview · Video Composer</title>
<style>
:root{color-scheme:dark;--mint:#a3ead0;--ink:#f4f5f0;--soft:#bbc6ca;--line:#344144}
*{box-sizing:border-box}
body{margin:0 auto;width:min(92%,1280px);padding:clamp(18px,5vh,60px) 0;background:#101618;
  color:var(--ink);font:16px/1.5 system-ui,sans-serif}
header,footer{border-color:var(--line);border-style:solid;border-width:0 0 1px;padding-bottom:20px}
header{display:flex;align-items:center;gap:12px;justify-content:space-between;flex-wrap:wrap}
h1{font:normal clamp(30px,4vw,52px)/1.1 Georgia,serif;letter-spacing:-.04em;margin:0}
.theme,.num,code{font:14px/1.5 ui-monospace,monospace;color:var(--mint)}
.theme{text-transform:uppercase;letter-spacing:.1em;overflow-wrap:anywhere;font-size:12px}
main{display:grid;grid-template-columns:minmax(0,1fr) minmax(302px,32%);gap:24px;margin:24px 0}
video{display:block;background:#000;width:100%;max-height:65vh;aspect-ratio:16/9;border-radius:10px}
p{margin:10px 0 0;color:var(--soft);font-size:14px}
#problem{color:#ffcb96}
#choices{display:grid;align-content:start;gap:10px}
button{display:grid;grid-template-columns:36px minmax(0,1fr);gap:14px;align-items:start;
  text-align:left;font:inherit;padding:16px;border-radius:10px;background:#182124;
  color:inherit;border:1px solid var(--line);cursor:pointer;overflow-wrap:anywhere}
button:hover{border-color:#88a29b}
button:focus-visible,video:focus-visible{outline:3px solid white;outline-offset:3px}
button[aria-pressed=true]{background:#1c3230;border-color:var(--mint)}
.num{border-radius:50%;width:36px;height:36px;text-align:center;line-height:36px;background:#0c1618}
button[aria-pressed=true] .num{color:#0c2521;background:var(--mint)}
strong,.artist,small{display:block}
strong{font-size:18px;font-weight:600;line-height:1.28}
.artist{font-size:14px;margin-top:2px}
small{color:var(--soft);margin-top:6px;font-size:13px}
footer{border-width:1px 0 0;padding-top:20px}
footer p{margin:0 0 10px}
code{display:block;overflow-wrap:anywhere;user-select:all}
@media(max-width:840px){
  main{grid-template-columns:minmax(0,1fr);gap:16px;margin:16px 0}
  header{padding-bottom:14px}
  button{padding:12px}
}
@media(max-width:840px) and (min-height:580px){
  section{position:sticky;top:0;z-index:1;background:#101618;padding:8px 0}
  video{max-height:42vh}
  button{scroll-margin-top:calc(42vh + 80px)}
}
</style>
</head>
<body>
<header><h1>Soundtrack preview</h1><span class="theme">Theme · $theme</span></header>
<main>
  <section aria-label="Movie preview">
    <video id="player" controls playsinline preload="auto" src="preview-01.mp4" aria-label="Movie preview"></video>
    <p id="problem" role="alert" hidden>Could not play this preview. Keep the MP4 files beside this page.</p>
    <p>$hint</p>
    <noscript>Enable JavaScript to switch previews or open the numbered MP4 files directly.</noscript>
  </section>
  <div id="choices" role="group" aria-label="Soundtrack options">
    $choices
  </div>
</main>
<footer>
  <p>To render the full film, run this command from Video Composer. Replace WORK_FOLDER with the preview folder.</p>
  <code aria-live="polite">scripts/soundtrack --select <span id="choice">1</span> --work "WORK_FOLDER"</code>
</footer>
<script>
const video = document.getElementById('player');
const buttons = document.querySelectorAll('#choices button');
const problem = document.getElementById('problem');
video.onerror = () => { problem.hidden = false; };
if (video.error) problem.hidden = false;
let pending;
function select(button) {
  if (button.getAttribute('aria-pressed') === 'true') return;
  for (const item of buttons) item.setAttribute('aria-pressed', item === button ? 'true' : 'false');
  document.getElementById('choice').textContent = button.dataset.id;
  problem.hidden = true;
  // A second click can arrive before the first replacement has loaded.
  const {at, speed} = pending ?? {at: video.ended ? 0 : video.currentTime, speed: video.playbackRate};
  const resume = !video.paused;
  pending = {at, speed};
  video.pause();
  video.onloadedmetadata = () => {
    video.currentTime = Math.min(at, video.duration);
    video.playbackRate = speed;
    pending = undefined;
  };
  // Reuse the same player for volume and mute. Play while the gesture is active.
  video.src = button.dataset.src;
  if (resume) video.play().catch(() => { if (video.error) problem.hidden = false; });
}
for (const button of buttons) button.onclick = () => select(button);
</script>
</body>
</html>
""")
