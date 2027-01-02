"""Turn ordered thumbnails into local, frame-exact candidate intervals."""
from __future__ import annotations

from dataclasses import dataclass
from itertools import groupby, zip_longest
from pathlib import Path
import subprocess
import tempfile

from .model import FPS
from .pipeline import _check_archive_before_publish, _guarded_source_read, _write_preview, write_json_atomic
from .review import validate_review_attachment, validate_review_jpeg
from .sampling import action_bursts, vision_schedule, refine_windows
from .vision_select import ACTION, exclusions, intersects, select_events, trace_events
from .moments import gaps
from .vision_cache import VisionCache, Budget
from .vision_provider import VisionClient, VisionError


@dataclass(frozen=True)
class VisionBatch:
    source: object
    window: int
    samples: tuple

    @property
    def positions(self):
        return [(f-self.samples[0])*1000//FPS for f in self.samples]


def split_batches(source, frames):
    # One common sample links adjacent batches. Never send a singleton tail twice.
    for i in range(0, len(frames), 5):
        window = frames[i:i+6]
        if i and len(window) == 1:
            break
        yield VisionBatch(source, i//5, tuple(window))


def plan_batches(catalog, policy="adaptive", *, allowed=False, rules=None):
    batches = []
    for source in catalog:
        plan = vision_schedule(source, policy)
        frames = plan.allowed if allowed else plan.base
        for a, b in gaps(0, source.duration_frames, exclusions(source, rules or {})):
            visible = sorted({a, b-1} | {f for f in frames if a <= f < b})
            batches.extend(split_batches(source, visible))
    return batches


def previews(ffmpeg, batch, folder):
    """Decode a bounded sequence on the project's 30 fps clock in one process."""
    images = []
    with tempfile.TemporaryDirectory(dir=folder, prefix="batch-") as tmp:
        start = batch.samples[0]
        select = "+".join(f"eq(n,{f-start})" for f in batch.samples)
        vf = f"fps={FPS},select='{select}',scale=480:480:force_original_aspect_ratio=decrease"
        subprocess.run([ffmpeg, "-v", "error", "-nostdin", "-protocol_whitelist", "file",
                        "-ss", f"{start/FPS:.9f}", "-i", str(batch.source.path), "-map", "0:V:0",
                        "-an", "-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1",
                        "-vf", vf, "-fps_mode", "passthrough", "-frames:v", str(len(batch.samples)),
                        "-q:v", "4", "-start_number", "0", str(Path(tmp)/"a%06d.jpg")],
                       capture_output=True, timeout=90, check=True)
        for i, frame in enumerate(batch.samples):
            file = Path(tmp)/f"a{i:06}.jpg"
            if not file.is_file():
                _write_preview(ffmpeg, batch.source.path, frame, file)
            validate_review_jpeg(validate_review_attachment(file, Path(tmp)))
            images.append(file.read_bytes())
    return images


def bind(batch, result, number):
    frame = dict(zip(result["seen"], batch.samples))
    for i, event in enumerate(result["events"]):
        yield dict(event, id=f"b{number}-e{i}", sha256=batch.source.sha256,
                   start=frame[event["first"]], end=frame[event["last"]]+1,
                   peak_frame=frame[event["peak"]], frames=batch.samples)


def supported_shots(rows):
    """Find continuous non-action shots in providers' per-picture descriptions.

    Only consider unambiguous, consecutive samples within the same request.
    A series of labels cannot prove an action, a reaction or a missing ending.
    """
    def batch_key(row):
        return row["sha256"], row["id"].split("-e")[0]

    for _, group in groupby(rows, key=batch_key):
        batch = list(group)
        samples = batch[0]["frames"]
        # Ignore sparse samples. A refined batch has at most six positions.
        if len(samples) < 3 or any(b-a > FPS//2 for a, b in zip(samples, samples[1:])):
            continue
        points = []
        for frame in samples:
            hits = [r for r in batch if r["start"] <= frame < r["end"]]
            item = hits[0] if len(hits) == 1 else None
            if (item and item["action"] not in ACTION | {"unknown"}
                    and not item["left_open"] and not item["right_open"]
                    and not {"obscured", "dark"}.intersection(item["signs"])):
                points.append(((item["action"], item["shot"]), frame, item))
            else:
                points.append((None, frame, None))
        for key, run in groupby(points, key=lambda x: x[0]):
            matches = list(run)
            if key is None or len(matches) < 3:
                continue
            support = {item["id"]:item for _, _, item in matches}
            first, last = matches[0][1], matches[-1][1]
            if len(support) < 2 or last-first < FPS:
                continue
            # Never relabel a partial piece of a longer merged observation.
            if any(r["start"] < first or r["end"] > last+1 for r in support.values()):
                continue
            yield dict(id="series-"+matches[0][2]["id"], ids=list(support),
                       sha256=batch[0]["sha256"], start=first, end=last+1,
                       peak_frame=matches[len(matches)//2][1], action=key[0], shot=key[1],
                       reaction=False, left_open=False, right_open=False,
                       signs=sorted({s for r in support.values() for s in r["signs"]}),
                       confidence=min(r["confidence"] for r in support.values()))


def merge_observations(rows, catalog, rules):
    blocked = {s.sha256: exclusions(s, rules) for s in catalog}
    out = []
    for row in sorted(rows, key=lambda x: (x["sha256"], x["start"])):
        if (out and out[-1]["sha256"] == row["sha256"] and out[-1]["action"] == row["action"]
                and row["start"] < out[-1]["end"]
                and not intersects(out[-1]["start"], row["end"], blocked[row["sha256"]])):
            previous = out[-1]
            previous["ids"].append(row["id"])
            previous["reaction"] |= row["reaction"]
            previous["signs"] = sorted(set(previous["signs"]+row["signs"]))
            if row["end"] >= previous["end"]:
                previous.update(end=row["end"], right_open=row["right_open"])
        else:
            out.append(dict(row, ids=[row["id"]]))
    return out


def vision_cut(request, archive, target):
    config = archive.vision
    profile = archive.vision_profile
    stats = archive.details["vision"]
    budget = Budget.for_job(archive.root, config)
    cache = VisionCache(archive, profile, request.ffmpeg_path)
    client = VisionClient(profile, budget.limit, stats, budget)
    client.progress = request.progress
    rules = config.get("rules", {})
    policy = config.get("sampling", "adaptive")
    sources = {s.sha256: s for s in archive.catalog}
    batches = _guarded_source_read(archive, lambda: plan_batches(archive.catalog, policy, rules=rules))
    write_json_atomic(request.work_dir/"vision-sampling.json", dict(
        base=[dict(sha256=b.source.sha256, frames=b.samples) for b in batches],
        minimum_calls=len(batches)+2))
    if not budget.used and not config.get("reuse") and len(batches)+2 > client.limit:
        raise VisionError("budget_exhausted")
    rows = []
    offline = profile.scope == "lan" and not getattr(archive, "approved", None)
    cold = not budget.used and not config.get("reuse")

    def process(batch, i):
        if (sources.get(batch.source.sha256) != batch.source or not 1 <= len(batch.samples) <= 6
                or any(type(f) is not int or not 0 <= f < batch.source.duration_frames
                       for f in batch.samples) or tuple(sorted(set(batch.samples))) != batch.samples):
            raise VisionError("invalid_observation")
        reply = None
        if offline:
            key = cache.staged_key(batch)
            reply = cache.load_batch(key, len(batch.samples), prior_only=True)
            if reply is None:
                raise VisionError("approval_required")
        elif profile.scope == "local":
            reply = cache.cached_observation(batch)
        images = None
        if reply is None:
            if cold and budget.used >= budget.limit:
                raise VisionError("budget_exhausted")
            images = (archive.approved(batch) if profile.scope == "lan" else
                      _guarded_source_read(archive, lambda: previews(request.ffmpeg_path, batch, request.work_dir),
                                           paths=(batch.source.path,)))
            key = cache.key(batch, images)
            reply = cache.load_batch(key, len(batch.samples))
        if reply is None:
            if profile.scope == "lan":
                client.authorize = lambda: archive.approved(batch)
            if not stats["probe_calls"]:
                client.probe(request.ffmpeg_path)
            reply = client.observe(images, batch.positions)
            cache.save_batch(key, reply)
            archive.note_source(batch.source.path)
        else:
            stats["cached_frames"] += len(batch.samples)
            archive.note_source(batch.source.path, "vision")
        if images is not None and profile.scope == "local":
            cache.save_observation_key(batch, images, key)
        rows.extend(bind(batch, reply, i))
    for i, batch in enumerate(batches):
        process(batch, i)
    from .quality import _window, motion_cues
    refined, denied = [], []
    base_rows = list(rows)
    dark = {}
    def refine(batch):
        item = dict(sha256=batch.source.sha256, frames=batch.samples)
        try:
            process(batch, len(batches)+len(refined))
        except VisionError as error:
            if str(error) != "budget_exhausted":
                raise
            denied.append(item)
        else:
            refined.append(item)

    queues = []
    for source in archive.catalog:
        motion = cache.load_motion(source)
        if motion is None:
            def measure_motion():
                spans = []
                return list(motion_cues(request.ffmpeg_path, source, dark_spans=spans)), spans
            motion = _guarded_source_read(archive, measure_motion, paths=(source.path,))
            cache.save_motion(source, *motion)
            archive.note_source(source.path)
        else:
            archive.note_source(source.path, "motion")
        cues, dark[source.sha256] = motion
        if policy == "action":
            cues.extend(request.local_event_cues)
            bursts = _guarded_source_read(archive, lambda: action_bursts(
                source, base_rows, cues, exclusions(source, rules)))
            queues.append([VisionBatch(source, i, frames) for i, frames in enumerate(bursts)])
        elif policy == "adaptive":
            cues.extend(request.local_event_cues)
            wanted = _guarded_source_read(archive, lambda: refine_windows(source, base_rows, cues))
            groups = []
            blocked = exclusions(source, rules)
            for f in wanted:
                if intersects(f, f+1, blocked):
                    continue
                if not groups or f - groups[-1][-1] > FPS//2 or intersects(groups[-1][-1], f+1, blocked):
                    groups.append([])
                groups[-1].append(f)
            for group in groups:
                for batch in split_batches(source, group):
                    refine(batch)
    # Share the refinement budget across clips instead of spending it on the first run.
    for wave in zip_longest(*queues):
        for batch in wave:
            if batch is not None:
                refine(batch)
    stats.update(base_batches=len(batches), refined_batches=len(refined), denied_batches=len(denied))
    write_json_atomic(request.work_dir/"vision-sampling.json", dict(
        base=[dict(sha256=b.source.sha256, frames=b.samples) for b in batches],
        policy=policy, refined=refined, denied=denied, dark_spans=dark, minimum_calls=len(batches)+2))
    stats["analysis_status"] = ("mixed" if stats["cached_frames"] else "fresh") if stats["vision_calls"] else "cache"
    write_json_atomic(request.work_dir/"vision-observations.json", dict(model=profile.model,
                      revision=profile.revision, events=rows))
    events = merge_observations(rows, archive.catalog, rules)
    def inspect(event):
        event["dark_spans"] = dark[event["sha256"]]
        length = min(12*FPS, event["end"]-event["start"])
        if length >= FPS:
            start = max(event["start"], min(event["end"]-length, event["peak_frame"]-length//2))
            measure = _window(request.ffmpeg_path, sources[event["sha256"]], start, length,
                              archive.cache, archive.guard, archive, cache.decoder, reuse=cache.roots[1:])
            event["penalty"] = measure["penalty"]
            if "dark" in measure["flags"] and not intersects(start, start+length, event["dark_spans"]):
                event["signs"] = sorted(set(event["signs"]) | {"dark"})
    def choose():
        _check_archive_before_publish(archive)
        return _guarded_source_read(archive, lambda: select_events(
            archive.catalog, events, request.analysis_brief, target, rules, archive.moments))

    for event in events:
        inspect(event)
    result, audit = choose()
    if result.cut_list is None:
        # Preserve the original edit whenever it already fits. Additional local
        # candidates never change raw observations or event recognition scores.
        supplemental = list(supported_shots(rows))
        if supplemental:
            for event in supplemental:
                inspect(event)
            events.extend(supplemental)
            alternate, more_audit = choose()
            if alternate.cut_list or alternate.shortfall.available_frames > result.shortfall.available_frames:
                result, audit = alternate, more_audit
    archive.vision_details = trace_events(result, audit, rows, profile)
    write_json_atomic(request.work_dir/"vision-decisions.json",
                      dict(decisions=audit, model=profile.model, revision=profile.revision))
    return result
