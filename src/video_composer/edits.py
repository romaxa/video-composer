"""Versioned, revision-checked edits to a saved linear OpenShot timeline."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, replace
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time

from .archive import read, digest
from .model import CutList, Scene, Source, FPS, SCHEMA_VERSION, validate_cut_list
from .moments import gaps as free_ranges
from .openshot_cli import OpenShotCLI
from .pipeline import _capture_baseline, _probe_video, write_json_atomic
from .preflight import DEFAULT_OPENSHOT, DEFAULT_FFMPEG, DEFAULT_FFPROBE
from .trip import fresh
from .verify import hash_file, verify_project, verify_movie, verify_source_integrity, verify_freshness


@dataclass(frozen=True)
class Clip:
    id: str | None
    path: str
    layer: int
    position: int
    start: int
    end: int

    @property
    def duration(self):
        return self.end - self.start


def frames(value):
    count = float(value) * FPS
    if abs(count - round(count)) > 0.001:
        raise ValueError("Off-grid trim requires manual review.")
    return round(count)


def linear(readback):
    data = OpenShotCLI._data(readback["overview"])
    fps = data["profile"]["fps"]
    if fps["num"] != FPS * fps["den"] or data.get("pagination", {}).get("next_offset") is not None:
        raise ValueError("Expected a complete 30 fps timeline.")
    files = {f["id"]: str(Path(f["path"]).resolve(strict=True)) for f in readback["files"]}
    items = sorted(data["items"], key=lambda r: r["timeline"]["start"])
    clips = []
    at = 0
    for item in items:
        if item.get("kind") != "clip" or item["source"].get("mapping") != "linear":
            raise ValueError("Transitions and time remapping require manual editing.")
        trim = item["source"]["trim"]
        clip = Clip(
            item["id"],
            files[item["file_id"]],
            item["layer"],
            frames(item["timeline"]["start"]),
            frames(trim["start"]),
            frames(trim["end"]),
        )
        if (
            clip.position != at
            or clip.duration <= 0
            or clip.start < 0
            or frames(item["timeline"]["end"]) != at + clip.duration
            or (clips and clip.layer != clips[0].layer)
        ):
            raise ValueError("Only a contiguous single-track edit can be changed safely.")
        clips.append(clip)
        at += clip.duration
    if not clips or len(clips) != data["counts"]["clips"] or data["counts"].get("transitions"):
        raise ValueError("Incomplete or unsupported timeline.")
    return clips


def inspect(project):
    revision = hash_file(project)
    adapter = OpenShotCLI(DEFAULT_OPENSHOT)
    clips = linear(adapter.read_timeline(project))
    check_revision(project, revision)
    return {
        "project": str(project),
        "revision": revision,
        "scenes": [dict(scene=i, **vars(c)) for i, c in enumerate(clips, 1)],
    }


def check_revision(project, expected):
    if not expected or hash_file(project) != expected:
        raise ValueError("Saved project changed. Inspect the current project before editing.")


def words(text):
    return set(re.findall(r"[^\W_]+", text.casefold()))


def find(index, query):
    """Match explicit local keywords and filenames, never guess a missing event."""
    record = read(index)
    files = {f["path"]: Source.from_dict(f) for f in record.get("files", []) if f.get("status") == "indexed"}
    if not files or digest([s.to_dict() for s in files.values()]) != record.get("catalog_digest"):
        raise ValueError("Invalid index. Resume the trip to update it.")
    spans = [(s, 0, s.duration_frames, "") for s in files.values()]
    status = read(index.parent / "run-report.json")
    if status.get("attempt") and status.get("catalog_digest") == record["catalog_digest"]:
        work = Path(status["attempt"])
        if work.resolve().parent == index.parent.resolve():
            for name, key in (("candidates", "intervals"), ("appearance-list", "appearances")):
                for row in read(work / (name + ".json")).get(key, []):
                    media = files.get(row["source_path"])
                    if not media:
                        continue
                    tags = [row.get("participant"), row.get("action"), *row.get("tags", [])]
                    spans.append(
                        (media, row["source_in_frame"], row["source_out_frame"], " ".join(filter(None, tags)))
                    )
    requested = words(query)
    if not requested:
        raise ValueError("Provide a local search term.")
    hits = []
    for media, start, end, labels in spans:
        relative = media.path.relative_to(record["source"])
        if requested <= words(str(relative) + " " + labels) and 0 <= start < end <= media.duration_frames:
            hits.append(dict(path=str(media.path), start=start, end=end, labels=labels, sha256=media.sha256))
    return sorted(hits, key=lambda h: (not h["labels"], h["path"], h["start"]))


def choose(hits, clips, count):
    if count <= 0:
        raise ValueError("Expected a positive number of frames.")
    for hit in hits:
        path = hit["path"]
        used = [(c.start, c.end) for c in clips if c.path == path]
        for a, b in free_ranges(hit["start"], hit["end"], used):
            if b - a >= count:
                if hash_file(Path(path)) != hit["sha256"]:
                    raise ValueError("Indexed source changed. Resume the trip before selecting it.")
                return Clip(None, path, clips[0].layer, 0, a, a + count)
    raise ValueError("No unused matching interval is long enough.")


def change(clips, action, number, count=None, replacement=None):
    """Number means the target scene, or the preceding scene for insert."""
    if not (0 if action == "insert" else 1) <= number <= len(clips):
        raise ValueError("Invalid scene number.")
    new = list(clips)
    if action == "insert" and replacement:
        new.insert(number, replacement)
    elif action == "replace" and replacement:
        new[number - 1] = replacement
    elif action == "remove" and len(new) > 1:
        del new[number - 1]
    elif action == "shorten" and count is not None and 0 < count < new[number - 1].duration:
        old = new[number - 1]
        new[number - 1] = replace(old, end=old.start + count)
    else:
        raise ValueError("Invalid change or empty timeline.")
    pos = 0
    for i, c in enumerate(new):
        new[i] = replace(c, position=pos)
        pos += c.duration
    return new


def operations(before, after, files):
    left = {c.id: c for c in after if c.id}
    batch = []
    for c in before:
        if c.id not in left:
            batch.append(dict(method="clip.remove", params=dict(id=c.id)))
            continue
        values = {
            name: getattr(left[c.id], name) / FPS
            for name in ("end", "position")
            if getattr(left[c.id], name) != getattr(c, name)
        }
        if values:
            batch.append(dict(method="clip.set", params=dict(id=c.id, values=values)))
    for c in after:
        if c.id:
            continue
        file_id = next((row["id"] for row in files if str(Path(row["path"]).resolve()) == c.path), None)
        if file_id is None:
            batch.append({"method": "file.import", "as": "added", "params": {"path": c.path}})
            file_id = {"$ref": "added.id"}
        batch.append(
            dict(
                method="clip.add",
                params=dict(
                    file_id=file_id,
                    layer=c.layer,
                    position=c.position / FPS,
                    start=c.start / FPS,
                    end=c.end / FPS,
                ),
            )
        )
    return batch


def plan(clips):
    sources = {}
    rows = []
    for c in clips:
        if c.path not in sources:
            sources[c.path] = _capture_baseline(_probe_video(DEFAULT_FFPROBE, Path(c.path)))
        rows.append(
            Scene(c.path, c.start, c.end, c.position, c.position + c.duration, sources[c.path].has_audio)
        )
    cut = CutList(SCHEMA_VERSION, FPS, rows[-1].timeline_out_frame, tuple(rows), tuple(sources.values()))
    validate_cut_list(cut)
    return cut


def protected(adapter, session, clips):
    result = {}
    for c in clips:
        if c.id:
            data = adapter._data(adapter.call("clip", "get", c.id, session_id=session))
            # File bindings and time fields are checked separately against the cut.
            result[c.id] = {
                k: v for k, v in data.items() if k not in {"reader", "image", "position", "end", "duration"}
            }
    return result


def edit(project, revision, action, number, *, count=None, index=None, query=None):
    project = project.expanduser().resolve(strict=True)
    if project.suffix.casefold() != ".osp":
        raise ValueError("Expected a saved .osp file.")
    check_revision(project, revision)
    adapter = OpenShotCLI(DEFAULT_OPENSHOT)
    session = adapter.start_session(project)
    try:
        native = adapter.read_timeline_from_session(session)
        check_revision(project, revision)
        before = linear(native)
        replacement = None
        if action in {"insert", "replace"}:
            if not index or not query:
                raise ValueError("Choose an index and search term.")
            if not (0 if action == "insert" else 1) <= number <= len(before):
                raise ValueError("Invalid scene number.")
            if count is None:
                count = before[number - 1].duration if action == "replace" else FPS * 5
            replacement = choose(find(index.resolve(strict=True), query), before, count)
        after = change(before, action, number, count, replacement)
        cut = plan(after)
        retained = protected(adapter, session, after)
        ops = operations(before, after, native["files"])
        expected = native["overview"]["revision"]
        with tempfile.TemporaryDirectory(prefix="vc-change-") as tmp:
            path = Path(tmp) / "changes.json"
            path.write_text(json.dumps(ops))
            argv = ("edit", "apply", "--json", "@" + str(path), "--expect-revision", str(expected))
            adapter.call(*argv, "--dry-run", session_id=session)
            check_revision(project, revision)
            adapter.call(*argv, session_id=session)
        # Never overwrite the user's project, even on a failed or interrupted save.
        root = project.parent
        if (root / "changes.json").is_file() and read(root / "changes.json").get("output") == str(project):
            root = root.parent
        dest = fresh(root, "edit")
        dest.mkdir(mode=0o700)
        osp, mp4 = dest / "film.osp", dest / "film.mp4"
        check_revision(project, revision)
        adapter.call("project", "save", str(osp), session_id=session)
    finally:
        adapter.stop_session(session, discard=True)
    saved_hash = hash_file(osp)
    session = adapter.start_session(osp)
    try:
        reopened = adapter.read_timeline_from_session(session)
        observed = linear(reopened)
        verify_project(adapter, osp, cut, readback=reopened)
        for old, new in zip(after, observed):
            if (old.id and old.id != new.id) or old.layer != new.layer:
                raise ValueError("Unexpected clip ID or layer change.")
        if retained != protected(adapter, session, after):
            raise ValueError("A protected clip property changed. No verified edit published.")
    finally:
        adapter.stop_session(session)
    check_revision(project, revision)
    check_revision(osp, saved_hash)
    final = adapter.reopen_and_export(osp, mp4, cut.target_frames)
    verify_project(adapter, osp, cut, readback=final)
    movie = verify_movie(DEFAULT_FFMPEG, DEFAULT_FFPROBE, mp4, cut)
    verify_source_integrity(cut)
    check_revision(project, revision)
    check_revision(osp, saved_hash)
    result = dict(
        schema_version=1,
        status="verified",
        osp_path=str(osp),
        osp_sha256=saved_hash,
        mp4_path=str(mp4),
        mp4_sha256=hash_file(mp4),
        verified_at_ns=time.time_ns(),
        **movie,
    )
    verify_freshness(osp, mp4, result)
    write_json_atomic(dest / "cut-list.json", cut.to_dict())
    write_json_atomic(
        dest / "changes.json",
        dict(
            source=str(project),
            revision=revision,
            output=str(osp),
            action=action,
            scene=number,
            before=[vars(c) for c in before],
            after=[vars(c) for c in observed],
            operations=ops,
        ),
    )
    write_json_atomic(dest / "report.json", result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("inspect", "find", "remove", "shorten", "replace", "insert"))
    parser.add_argument("project", nargs="?", type=Path)
    parser.add_argument("--revision")
    parser.add_argument("--scene", type=int)
    parser.add_argument("--frames", type=int)
    parser.add_argument("--index", type=Path)
    parser.add_argument("--query")
    args = parser.parse_args(argv)
    try:
        if args.action == "find":
            if not args.index or not args.query:
                parser.error("find requires --index and --query")
            report = find(args.index.resolve(strict=True), args.query)
        elif not args.project:
            parser.error("Specify the saved .osp project")
        elif args.action == "inspect":
            report = inspect(args.project.resolve(strict=True))
        else:
            if not args.revision or args.scene is None:
                parser.error("Provide --revision and --scene after inspecting the saved project")
            report = edit(
                args.project,
                args.revision,
                args.action,
                args.scene,
                count=args.frames,
                index=args.index,
                query=args.query,
            )
            print("open " + shlex.quote(report["mp4_path"]), file=sys.stderr)
            print(
                'open -na "OpenShot Video Editor" --args ' + shlex.quote(report["osp_path"]), file=sys.stderr
            )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    except (OSError, KeyError, TypeError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print("Правка остановлена. " + str(exc), file=sys.stderr)
        return 1
